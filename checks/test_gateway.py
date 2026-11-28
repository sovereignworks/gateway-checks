from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from .suite_compare import new_reds
from .targets import CHECKS_ROOT, TargetConfigError, UvSettings, load_target, matches_path
from .test_edits import (
    REPO, approval_matches, in_checkout, is_test_path, main as analyse_main, pull_for_patch,
    repo_approval_matches, rollback_approved,
)
from .first_use import _classify_first_use, _new_red_first_use_tests
from .pair import main as pair_main, run_suite, selected_test_files, test_command, test_count_drops, test_counts
from .pair import PackageTimeout
from .pytest_junit import (
    configure_environment, group_test_files, main as pytest_main, package_source_paths, pytest_argv, pytest_settings,
    reject_package_metadata, runner_plugins, selected_files, validate_collection, write_ini,
)


SOV_REPO = 'sovereignworks/sov'


def legacy_sov_target():
    return patch('checks.pair.load_target', return_value=replace(load_target(SOV_REPO), uv=None))


class TargetRepos(unittest.TestCase):
    def run_check(self, script, *args, repo=''):
        path = Path(__file__).with_name(script)
        return subprocess.run(
            [sys.executable, '-I', '-B', str(path), *args],
            env={**os.environ, 'GITHUB_REPOSITORY': repo},
            capture_output=True, text=True, timeout=10,
        )

    def example_config(self, *, test='', protected='', extra=''):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = root / 'repos' / 'example-org__program.toml'
            config.parent.mkdir()
            config.write_text(
                '[test]\ncommand = ["test-runner", "{junit}"]\n'
                f'{test}'
                '[protected]\npaths = []\n'
                f'{protected}'
                '[runner]\nlabel = "gateway"\n'
                '[approvals]\ndir = "approvals/example-org__program"\n'
                f'{extra}',
                encoding='utf-8',
            )
            with patch('checks.targets.CHECKS_ROOT', root):
                return load_target('Example-Org/Program')

    def test_configured_repos_pass(self):
        for repo in (REPO, SOV_REPO):
            with self.subTest(repo=repo):
                result = self.run_check('targets.py', repo)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_config_file_onboards_a_new_owner(self):
        self.assertEqual(self.example_config().command, ('test-runner', '{junit}'))

    def test_defaults_apply_without_custom_protected_paths(self):
        config = self.example_config()
        for path in (
            'conftest.py', 'nested/pytest.ini', 'nested/tox.ini', 'setup.cfg', 'pyproject.toml',
            'nested/project.dist-info/entry_points.txt', 'project.egg-info/PKG-INFO',
            '.github/workflows/example.yml', 'docs/CODEOWNERS',
        ):
            with self.subTest(path=path):
                self.assertTrue(config.is_protected(path))

    def test_uv_defaults_apply_without_custom_protected_paths(self):
        config = self.example_config(
            extra='[test.packages.demo]\n'
                  '[test.uv]\n'
                  'enabled = true\n'
                  'bin = "/trusted/uv"\n'
                  'cache_dir = "/trusted/cache"\n'
                  'python = "/trusted/python3"\n',
        )
        legacy = self.example_config()
        for filename in ('uv.lock', 'uv.toml', '.python-version', '.python-versions'):
            for path in (filename, f'packages/demo/{filename}'):
                with self.subTest(path=path):
                    self.assertTrue(config.is_protected(path))
                    self.assertFalse(legacy.is_protected(path))

    def test_config_cannot_disable_defaults(self):
        for field in ('inherit_defaults = false', 'disable_defaults = true'):
            with self.subTest(field=field):
                with self.assertRaisesRegex(TargetConfigError, 'unsupported protected keys'):
                    self.example_config(protected=f'{field}\n')

    def test_pytest_ini_options_are_validated(self):
        for setting in (
            'addopts = "-p untrusted"', 'minversion = "8"', 'pythonpath = [1]',
            'asyncio_mode = "auto\\u2028addopts = --untrusted-option"',
        ):
            with self.subTest(setting=setting):
                with self.assertRaisesRegex(TargetConfigError, 'test.ini_options'):
                    self.example_config(extra=f'[test.ini_options]\n{setting}\n')
        for names in ('["no:capture"]', '["bad/name"]', '["pkg.plugin", "pkg.plugin"]'):
            with self.subTest(names=names):
                with self.assertRaisesRegex(TargetConfigError, 'test.plugins'):
                    self.example_config(test=f'plugins = {names}\n')

    def test_allowed_ini_options_are_written_for_pytest(self):
        config = self.example_config(
            test='plugins = ["runner_fixture.plugin"]\n',
            extra='[test.ini_options]\n'
                  'asyncio_mode = "auto"\n'
                  'markers = ["asyncio: async test", "integration: integration test"]\n'
                  'filterwarnings = ["error", "ignore:sample"]\n'
                  'pythonpath = ["src", "some path"]\n'
                  'testpaths = ["other"]\n',
        )
        self.assertEqual(config.plugins, ('runner_fixture.plugin',))
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory).resolve()
            root = scratch / 'target'
            ini = scratch / 'pytest.ini'
            paths = [root / path for path in config.ini_options['pythonpath']]
            write_ini(ini, config.ini_options, paths)
            self.assertEqual(ini.read_text(encoding='utf-8'), (
                '[pytest]\n'
                'asyncio_mode = auto\n'
                'markers =\n'
                '    asyncio: async test\n'
                '    integration: integration test\n'
                'filterwarnings =\n'
                '    error\n'
                '    ignore:sample\n'
                f'pythonpath = {shlex.join([str(root / "src"), str(root / "some path")])}\n'
            ))

    def test_unknown_package_key_is_refused(self):
        with self.assertRaisesRegex(TargetConfigError, r'unsupported test\.packages\.demo keys.*addopts'):
            self.example_config(extra='[test.packages.demo]\naddopts = "-p untrusted"\n')

    def test_unknown_uv_keys_are_refused(self):
        for table, key in (('test.uv', 'no_sync'), ('test.packages.demo', 'uv_command')):
            with self.subTest(table=table, key=key):
                with self.assertRaisesRegex(TargetConfigError, rf'unsupported {re.escape(table)} keys.*{key}'):
                    self.example_config(extra=f'[{table}]\n{key} = true\n')

    def test_uv_settings_are_validated(self):
        for table, setting in (
            ('test.uv', 'enabled = "true"'),
            ('test.uv', 'bin = "uv"'),
            ('test.uv', 'cache_dir = "cache"'),
            ('test.uv', 'python = "python3"'),
            ('test.packages.demo', 'uv_package = ["demo"]'),
            ('test.packages.demo', 'uv_extras = "dev"'),
            ('test.packages.demo', 'uv_groups = [true]'),
            ('test.packages.demo', 'uv_project = "other"'),
        ):
            with self.subTest(setting=setting):
                with self.assertRaisesRegex(TargetConfigError, setting.split()[0]):
                    self.example_config(extra=f'[{table}]\n{setting}\n')

    def test_enabled_uv_requires_all_trusted_paths(self):
        fields = {
            'bin': 'bin = "/trusted/uv"\n',
            'cache_dir': 'cache_dir = "/trusted/cache"\n',
            'python': 'python = "/trusted/python3"\n',
        }
        for field in fields:
            with self.subTest(field=field):
                extra = '[test.packages.demo]\n[test.uv]\nenabled = true\n'
                extra += ''.join(value for key, value in fields.items() if key != field)
                with self.assertRaisesRegex(TargetConfigError, rf'test\.uv\.{field} is required'):
                    self.example_config(extra=extra)

    def test_default_uv_package_name_is_validated(self):
        with self.assertRaisesRegex(TargetConfigError, r'test\.packages\.bad name\.uv_package'):
            self.example_config(extra='[test.packages."bad name"]\n')

    def test_sov_uv_uses_trusted_package_settings(self):
        config = load_target(SOV_REPO)
        self.assertEqual(config.uv, UvSettings(
            Path('/usr/local/bin/uv'), Path('/opt/gateway/uv-cache'), Path('/usr/bin/python3'),
        ))
        self.assertEqual(len(config.packages), 20)
        packages = {'sov-works': 'sovereignworks', 'sov-works-site': 'sov-common'}
        extras = {'sov-qual': ('test',), 'sov-works': ('test',)}
        for name, settings in config.packages.items():
            with self.subTest(package=name):
                self.assertEqual(settings.uv_project, 'workspace')
                self.assertEqual(settings.uv_package, packages.get(name, name))
                self.assertEqual(settings.uv_extras, extras.get(name, ('dev',)))
                self.assertEqual(settings.uv_groups, ('dev',) if name in ('sov-log', 'sov-secrets') else ())

    def test_package_ini_uses_trusted_settings_and_repo_defaults(self):
        config = self.example_config(
            test='plugins = ["runner_fixture.repo"]\n',
            extra='[test.ini_options]\n'
                  'filterwarnings = ["error"]\n'
                  'pythonpath = ["shared"]\n'
                  '[test.packages.demo]\n'
                  'testpaths = ["nested/tests", "tests"]\n'
                  'pythonpath = [".", "some path"]\n'
                  'markers = ["serial: requires exclusive execution"]\n'
                  'timeout = 300\n'
                  'timeout_method = "thread"\n'
                  'deselect = ["tests/test_sample.py::test_excluded"]\n'
                  'plugins = ["runner_fixture.repo", "runner_fixture.package"]\n',
        )
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory).resolve()
            root = scratch / 'target'
            package = root / 'packages/demo'
            ini = scratch / 'pytest.ini'
            options, paths, plugins, deselect = pytest_settings(config, root, package)
            write_ini(ini, options, paths)
            self.assertEqual(ini.read_text(encoding='utf-8'), (
                '[pytest]\n'
                'testpaths = nested/tests tests\n'
                'filterwarnings =\n'
                '    error\n'
                f'pythonpath = {shlex.join([str(package), str(package / "some path")])}\n'
                'markers =\n'
                '    serial: requires exclusive execution\n'
                'timeout = 300\n'
                'timeout_method = thread\n'
            ))
            self.assertEqual(plugins, ('runner_fixture.repo', 'runner_fixture.package'))
            argv = pytest_argv(package, ini, plugins, ['tests/test_sample.py'], deselect)
            self.assertEqual(argv[-3:], [
                '--deselect=tests/test_sample.py::test_excluded', '--', 'tests/test_sample.py',
            ])
            self.assertEqual(pytest_settings(config, root, root / 'packages/other'), (
                {'testpaths': ('tests',), **config.ini_options}, [root / 'shared'],
                config.plugins, (),
            ))

    def test_package_plugin_cannot_resolve_inside_checkout(self):
        config = self.example_config(
            extra='[test.packages.demo]\n'
                  'pythonpath = ["plugin-src"]\n'
                  'plugins = ["gateway_package_plugin"]\n',
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = root / 'packages/demo'
            source = package / 'plugin-src/gateway_package_plugin.py'
            source.parent.mkdir(parents=True)
            source.write_text('raise AssertionError("imported")\n', encoding='utf-8')
            _, paths, names, _ = pytest_settings(config, root, package)
            with self.assertRaisesRegex(ValueError, 'resolves inside the target checkout'):
                runner_plugins(root, names, [*paths, *package_source_paths(root)])

    def test_unconfigured_repo_fails_before_using_target_paths(self):
        repo = 'another-owner/gateway-sandbox'
        base, head = 'a' * 40, 'b' * 40
        for script, args in (
            ('targets.py', (repo,)),
            ('test_edits.py', ('unused', base, head)),
            ('pair.py', ('unused-base', 'unused-head', repo, base, head, '')),
        ):
            with self.subTest(script=script):
                result = self.run_check(script, *args, repo=repo)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('missing trusted config', result.stderr)
                self.assertIn(repo, result.stderr)

    def test_bad_config_name_is_refused(self):
        for name in ('../x', 'owner/..', 'owner/.', 'a/b/c'):
            with self.subTest(name=name):
                result = self.run_check('targets.py', name)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('invalid repository name', result.stderr)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            symlink = root / 'repos' / 'sovereignworks__sov.toml'
            symlink.parent.mkdir()
            symlink.symlink_to(CHECKS_ROOT / 'repos' / symlink.name)
            with patch('checks.targets.CHECKS_ROOT', root):
                with self.assertRaisesRegex(TargetConfigError, 'trusted config must be a regular checkout file'):
                    load_target(SOV_REPO)

    def test_sov_command_loads_from_its_trusted_toml(self):
        with (CHECKS_ROOT / 'repos/sovereignworks__sov.toml').open('rb') as stream:
            config = tomllib.load(stream)
        self.assertEqual(test_command(SOV_REPO), config['test']['command'])
        self.assertEqual(test_command(SOV_REPO)[-2:], ['{checks}/pytest_junit.py', '{junit}'])
        self.assertEqual(config['test']['plugins'], ['pytest_timeout'])

    def test_sandbox_config_preserves_the_v02_command_and_approval_path(self):
        config = load_target(REPO)
        self.assertEqual(list(config.command), [
            'python3', '-I', '-B', '{checks}/unittest_junit.py', '{junit}',
        ])
        self.assertEqual(config.test_paths, ())
        self.assertEqual(config.protected_paths, ())
        self.assertEqual(config.approvals_dir, 'approvals')
        self.assertIsNone(config.packages)
        self.assertIsNone(config.uv)


class TestEdits(unittest.TestCase):
    def test_paths(self):
        for path in ('tests/nested/data.json', 'test_root.py', 'jobs/test_job.py'):
            with self.subTest(path=path):
                self.assertTrue(is_test_path(path))
        self.assertFalse(is_test_path('jobs/contest_job.py'))

    def test_sov_protected_paths(self):
        config = load_target(SOV_REPO)
        for path in (
            '.github/workflows/example.yml',
            'packages/sov-ops/hosts/nested/example.toml',
            'packages/sov-agent/sov_agent/redaction.py',
            'migrations/0001.sql',
            'packages/example/db/migrations/nested/0001.sql',
            'packages/x/tests/nested/fixtures.json',
            'uv.lock',
            'packages/sov-works/uv.lock',
        ):
            with self.subTest(path=path):
                self.assertTrue(config.is_protected(path))
        for path in (
            'packages/example/migrations.py', 'packages/x/tests/test_sample.py',
            'packages/x/tests/nested/sample_test.py',
        ):
            with self.subTest(path=path):
                self.assertFalse(config.is_protected(path))

    def test_analyse_gates_protected_changes(self):
        conftest = 'packages/x/tests/conftest.py'
        for name in (
            conftest, 'pyproject.toml', 'packages/x/demo.dist-info/entry_points.txt',
            'packages/x/demo.egg-info/PKG-INFO', 'CODEOWNERS', 'deploy/apply.py',
            'packages/sov-ops/apply.py', 'packages/x/tests/helper.py',
            'uv.lock', 'packages/sov-works/uv.lock',
            'uv.toml', 'packages/x/uv.toml',
            '.python-version', 'packages/x/.python-version',
            '.python-versions', 'packages/x/.python-versions',
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                scratch = Path(directory).resolve()
                root = scratch / 'target'
                source = root / name
                source.parent.mkdir(parents=True)
                output = scratch / 'output'

                def git(*args):
                    return subprocess.check_output(
                        ['git', '-C', str(root), '-c', 'user.name=Gateway Test',
                         '-c', 'user.email=gateway@example.invalid', *args],
                        text=True, timeout=10,
                    ).strip()

                previous = Path.cwd()
                with patch.dict(os.environ, {
                    'GITHUB_REPOSITORY': SOV_REPO, 'GITHUB_EVENT_PATH': '', 'GITHUB_OUTPUT': str(output),
                    'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                }), patch('checks.test_edits.CHECKS_ROOT', scratch):
                    git('init', '-q')
                    if name != conftest:
                        source.write_text('base\n', encoding='utf-8')
                        git('add', '--', name)
                    git('commit', '-qm', 'base', '--allow-empty')
                    base = git('rev-parse', 'HEAD')
                    source.write_text('head\n', encoding='utf-8')
                    git('add', '--', name)
                    git('commit', '-qm', 'candidate')
                    head = git('rev-parse', 'HEAD')
                    patch_id = in_checkout(root, base, head)
                    try:
                        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
                            self.assertEqual(analyse_main(root, base, head), 1)
                        self.assertIn(f'protected edit needs approval for patch {patch_id}', errors.getvalue())
                        self.assertFalse(output.exists())
                        if name == conftest:
                            approval = scratch / load_target(SOV_REPO).approvals_dir / f'{patch_id[:16]}.json'
                            approval.parent.mkdir(parents=True, exist_ok=True)
                            approval.write_text(json.dumps({'patch_id': patch_id}), encoding='utf-8')
                            with redirect_stdout(io.StringIO()):
                                self.assertEqual(analyse_main(root, base, head), 0)
                            self.assertEqual(output.read_text(encoding='utf-8'), f'approved_patch={patch_id}\n')
                    finally:
                        os.chdir(previous)

    def test_approval_requires_full_id(self):
        expected = 'a' * 40
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / f'{expected[:16]}.json'
            self.assertFalse(approval_matches(path, expected))
            path.write_text('{"patch_id":"' + 'a' * 16 + 'b' * 24 + '"}', encoding='utf-8')
            self.assertFalse(approval_matches(path, expected))
            path.write_text('{"patch_id":"' + expected + '"}', encoding='utf-8')
            self.assertTrue(approval_matches(path, expected))

    def test_approvals_do_not_cross_repositories(self):
        expected = 'a' * 40
        filename = f'{expected[:16]}.json'
        sandbox = load_target(REPO)
        sov = load_target(SOV_REPO)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with patch('checks.test_edits.CHECKS_ROOT', root):
                for target, other in ((sandbox, sov), (sov, sandbox)):
                    with self.subTest(target=target.approvals_dir):
                        approval = root / target.approvals_dir / filename
                        approval.parent.mkdir(parents=True, exist_ok=True)
                        approval.write_text(json.dumps({'patch_id': expected}), encoding='utf-8')
                        self.assertTrue(repo_approval_matches(target, expected))
                        self.assertFalse(repo_approval_matches(other, expected))
                        approval.unlink()

    def test_rollback_requires_label_bot_and_unique_inverse(self):
        expected = 'a' * 40
        pr = {'base': {'ref': 'main', 'repo': {'full_name': REPO}},
              'user': {'login': 'sov-writer[bot]', 'type': 'Bot'},
              'labels': [{'name': 'rollback'}]}
        self.assertTrue(rollback_approved(pr, expected, lambda: iter([expected])))
        for change, ids in (({'labels': []}, [expected]),
                            ({'user': {'login': 'someone[bot]', 'type': 'Bot'}}, [expected]),
                            ({'user': {'login': 'sov-writer[bot]', 'type': 'User'}}, [expected]),
                            ({'base': {'ref': 'other', 'repo': {'full_name': REPO}}}, [expected]),
                            ({}, ['b' * 40]), ({}, [expected, expected])):
            with self.subTest(change=change, ids=ids):
                self.assertFalse(rollback_approved({**pr, **change}, expected, lambda: iter(ids)))

    def test_pull_request_metadata_is_bound_to_the_checked_shas(self):
        base, head = 'a' * 40, 'b' * 40
        pr = {'base': {'sha': base}, 'head': {'sha': head}}
        event = {'pull_request': pr}
        self.assertEqual(pull_for_patch('pull_request', event, base, head, '', None), pr)
        self.assertEqual(pull_for_patch('pull_request', event, base, 'c' * 40, '', None), {})
        self.assertEqual(pull_for_patch('pull_request', {}, base, head, '', None), {})


class PytestAdapter(unittest.TestCase):
    def test_pytest_environment_disables_ambient_options_and_plugins(self):
        env = {'PYTEST_ADDOPTS': '--untrusted-option', 'PYTEST_PLUGINS': 'untrusted', 'PATH': '/bin'}
        configure_environment(env)
        self.assertEqual(env, {'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'PATH': '/bin'})

    def test_uv_adapter_enters_the_explicit_package_before_selecting_tests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = root / 'packages/sov-agent'
            package.mkdir(parents=True)
            env = {
                'GATEWAY_TARGET_REPO': SOV_REPO, 'GATEWAY_CHECKOUT_ROOT': str(root),
                'GATEWAY_PYTEST_PACKAGE_DIR': str(package), 'UV_PROJECT_ENVIRONMENT': sys.prefix,
            }

            def check_cwd(checkout, selection):
                self.assertEqual(checkout, root)
                self.assertEqual(Path.cwd(), package)
                raise RuntimeError('selection reached')

            previous = Path.cwd()
            try:
                os.chdir(root)
                with patch.dict(os.environ, env, clear=True), \
                        patch('checks.pytest_junit.selected_files', side_effect=check_cwd):
                    with self.assertRaisesRegex(RuntimeError, 'selection reached'):
                        pytest_main('0:nonce')
                    with patch.dict(os.environ, {'UV_PROJECT_ENVIRONMENT': str(root / 'other-venv')}):
                        with self.assertRaisesRegex(RuntimeError, 'requires the uv project environment'):
                            pytest_main('0:nonce')
            finally:
                os.chdir(previous)

    def test_configured_runner_plugin_is_passed_as_p(self):
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory).resolve()
            root = scratch / 'target'
            source = scratch / 'runner' / 'gateway_runner_fixture' / 'plugin.py'
            source.parent.mkdir(parents=True)
            source.with_name('__init__.py').touch()
            source.write_text('VALUE = 1\n', encoding='utf-8')
            name = 'gateway_runner_fixture.plugin'
            with patch.object(sys, 'path', [str(source.parents[1]), *sys.path]), patch.dict(sys.modules):
                plugins = runner_plugins(root, (name,), [])
            self.assertEqual([Path(plugin.__file__) for plugin in plugins], [source])
            ini = scratch / 'pytest.ini'
            self.assertEqual(pytest_argv(root, ini, (name,), ['test_foo.py']), [
                '-c', str(ini), '--rootdir', str(root), '--confcutdir', str(root),
                '--import-mode=importlib', '-p', 'no:cacheprovider', '-p', name, '--', 'test_foo.py',
            ])

    def test_checkout_plugins_are_refused_before_import(self):
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory).resolve()
            root = scratch / 'target'
            runner = scratch / 'runner'
            runner.mkdir()
            source = root / 'packages/x/src'
            source.mkdir(parents=True)
            (source / 'gateway_untrusted_plugin.py').write_text('raise AssertionError("imported")\n', encoding='utf-8')
            (runner / 'gateway_untrusted_plugin.py').write_text('VALUE = 1\n', encoding='utf-8')
            (runner / 'gateway_plugin_symlink.py').symlink_to(source / 'gateway_untrusted_plugin.py')
            with patch.object(sys, 'path', [str(runner), *sys.path]):
                for name in ('gateway_untrusted_plugin', 'gateway_plugin_symlink'):
                    with self.subTest(name=name):
                        with self.assertRaisesRegex(ValueError, 'resolves inside the target checkout'):
                            runner_plugins(root, (name,), package_source_paths(root))
                with self.assertRaisesRegex(ValueError, 'not importable from the runner'):
                    runner_plugins(root, ('gateway_missing_plugin',), [])

    def test_package_metadata_in_source_paths_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / 'packages/x/src'
            parent = source / 'nested'
            parent.mkdir(parents=True)
            self.assertEqual(package_source_paths(root), [source, source.parent])
            for name in ('example.dist-info', 'example.egg-info'):
                with self.subTest(name=name):
                    metadata = parent / name
                    metadata.mkdir()
                    with self.assertRaisesRegex(ValueError, 'source path contains package metadata'):
                        reject_package_metadata(package_source_paths(root))
                    metadata.rmdir()
            reject_package_metadata(package_source_paths(root))

    def test_selected_files_and_collection_allow_an_empty_selected_module(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            paths = ['test_empty.py', 'test_one.py']
            for name in paths:
                (root / name).touch()
            selected = selected_files(root, json.dumps(paths))
            self.assertEqual(selected, paths)
            validate_collection(root, set(selected), {root / 'test_one.py'})
            with self.assertRaisesRegex(ValueError, 'not requested'):
                validate_collection(root, set(selected), {root / 'test_other.py'})
            with self.assertRaisesRegex(ValueError, 'outside the checkout'):
                validate_collection(root, set(selected), {root.parent / 'test_outside.py'})
            for selection in (None, '[]', '["../test_outside.py"]'):
                with self.subTest(selection=selection), self.assertRaises(ValueError):
                    selected_files(root, selection)

    def test_selection_groups_both_sov_jobs_test_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            names = [
                'packages/sov-agent/tests/test_agent.py',
                'packages/sov-jobs/sov_jobs/tests/nested/test_job.py',
                'packages/sov-jobs/tests/example_test.py',
                'packages/sov-jobs/sov_jobs/tests/helper.py',
            ]
            entries = b''.join(os.fsencode(name) + b'\0' for name in names)
            for name in names:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            with patch('checks.pair.subprocess.check_output', return_value=entries):
                paths = selected_test_files(root, 'a' * 40, load_target(SOV_REPO).test_paths)
            self.assertEqual(group_test_files(root, paths), {
                root / 'packages/sov-agent': names[:1],
                root / 'packages/sov-jobs': names[1:3],
            })


class SuiteComparison(unittest.TestCase):
    def test_only_new_reds_are_returned(self):
        known = '<testcase classname="test_sample" name="test_known"><failure/></testcase>'
        new = '<testcase classname="test_sample" name="test_new"><error/></testcase>'
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'base.xml'
            head = Path(directory) / 'head.xml'
            base.write_text(f'<testsuite tests="1">{known}</testsuite>', encoding='utf-8')
            head.write_text(f'<testsuite tests="2">{known}{new}</testsuite>', encoding='utf-8')
            self.assertEqual(new_reds(base, head), ['test_sample.py::test_new'])

    def test_first_use_only_retries_new_red(self):
        red = {'status': 'RED', 'reason': 'failure'}
        passed = {'status': 'PASS', 'reason': 'passed'}
        snapshot = {'tests': ['known.py', 'new.py'], 'before': {'known.py': red, 'new.py': None}}
        after = {'known.py': red, 'new.py': red}
        self.assertIs(_classify_first_use(snapshot, after)[0], False)
        self.assertEqual(_new_red_first_use_tests(snapshot, after), ['new.py'])
        self.assertIs(_classify_first_use(snapshot, {**after, 'new.py': passed})[0], True)

    def test_count_guard_is_per_file(self):
        self.assertEqual(test_count_drops(Counter({'a': 2, 'b': 1}), Counter({'a': 1, 'c': 4})), ['a', 'b'])

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_pair_requires_the_matching_approval_for_a_count_drop(self):
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            base, head = scratch / 'base', scratch / 'head'
            test = 'import unittest\nclass Sample(unittest.TestCase):\n    def test_one(self): pass\n'
            for root, source in ((base, test + '    def test_two(self): pass\n'), (head, test)):
                (root / 'tests').mkdir(parents=True)
                (root / 'tests/test_sample.py').write_text(source, encoding='utf-8')
            expected = 'c' * 40
            with patch('checks.pair.in_checkout', return_value=expected):
                self.assertEqual(pair_main(base, head, 'gateway-sandbox', 'a' * 40, 'b' * 40, ''), 1)
                self.assertEqual(pair_main(base, head, 'gateway-sandbox', 'a' * 40, 'b' * 40, 'd' * 40), 1)
                self.assertEqual(pair_main(base, head, 'gateway-sandbox', 'a' * 40, 'b' * 40, expected), 0)

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_trusted_command_and_parent_report(self):
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            root = scratch / 'target'
            (root / 'tests').mkdir(parents=True)
            (root / '.gateway-test.json').write_text('invalid JSON', encoding='utf-8')
            (root / 'unittest_junit.py').write_text('raise SystemExit(7)', encoding='utf-8')
            source = root / 'tests/test_sample.py'
            source.write_text('import unittest\nclass Sample(unittest.TestCase):\n'
                              '    def test_red(self): self.fail("red")\n', encoding='utf-8')
            command = test_command('gateway-sandbox')
            xml = scratch / 'before.xml'
            self.assertEqual(len(run_suite(root, xml, command)), 1)
            self.assertEqual(test_counts(xml), Counter({'tests/test_sample.py': 1}))
            source.write_text('import os\nos._exit(0)\n', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'no usable result stream'):
                run_suite(root, scratch / 'after.xml', command)
            self.assertFalse((scratch / 'after.xml').exists())

    def test_missing_trusted_command_fails_closed(self):
        with self.assertRaisesRegex(ValueError, 'no test command'):
            test_command('missing-repo')

    def test_sov_selection_uses_paths_tracked_at_the_checked_sha(self):
        paths = (b'packages/example/tests/test_one.py\0'
                 b'packages/example/tests/nested/two_test.py\0'
                 b'packages/example/tests/conftest.py\0tests/test_other.py\0')
        sha = 'a' * 40
        root = Path('checkout')
        with patch('checks.pair.subprocess.check_output', return_value=paths) as git:
            self.assertEqual(selected_test_files(root, sha, load_target(SOV_REPO).test_paths), [
                'packages/example/tests/nested/two_test.py',
                'packages/example/tests/test_one.py',
            ])
        git.assert_called_once_with(
            ['git', 'ls-tree', '--full-tree', '-r', '--name-only', '-z', sha], cwd=root, timeout=300,
        )

    @unittest.skipUnless(
        hasattr(os, 'memfd_create') and find_spec('pytest') is not None and find_spec('pytest_timeout') is not None,
        'requires Linux, pytest, and the SOV-configured pytest-timeout plugin',
    )
    def test_sov_command_runs_only_selected_files(self):
        with legacy_sov_target(), tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            root = scratch / 'target'
            selected = 'packages/example/tests/test_selected.py'
            empty = 'packages/example/tests/test_empty.py'
            unselected = 'packages/example/tests/test_unselected.py'
            (root / selected).parent.mkdir(parents=True)
            (root / selected).write_text(
                'import os\nfrom sample import VALUE\n'
                'def test_pass():\n'
                '    assert VALUE == 1\n'
                '    assert os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"\n',
                encoding='utf-8',
            )
            (root / 'packages/example/sample.py').write_text('VALUE = 1\n', encoding='utf-8')
            (root / empty).write_text('HELPER = 1\n', encoding='utf-8')
            (root / unselected).write_text('def test_red(): assert False\n', encoding='utf-8')
            pytest_ini = root / 'pytest.ini'
            pytest_ini.write_text('[pytest]\naddopts = --untrusted-option\n', encoding='utf-8')
            (root / 'pyproject.toml').write_text(
                '[tool.pytest.ini_options]\naddopts = "--untrusted-option"\n', encoding='utf-8',
            )
            command = test_command(SOV_REPO)
            command[0] = sys.executable
            xml = scratch / 'selected.xml'
            self.assertEqual(run_suite(root, xml, command, [selected, empty], repo=SOV_REPO), set())
            self.assertEqual(test_counts(xml), Counter({selected: 1}))
            pytest_ini.unlink()
            xml = scratch / 'selected-with-pyproject.xml'
            self.assertEqual(run_suite(root, xml, command, [selected], repo=SOV_REPO), set())
            self.assertEqual(test_counts(xml), Counter({selected: 1}))
            with self.assertRaisesRegex(RuntimeError, 'no usable result stream'):
                run_suite(root, scratch / 'missing-selection.xml', command, repo=SOV_REPO)

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_package_processes_share_the_side_timeout(self):
        with legacy_sov_target(), tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory).resolve()
            root = scratch / 'target'
            paths = ['packages/a/tests/test_sample.py', 'packages/b/tests/test_sample.py']
            for name in paths:
                path = root / name
                path.parent.mkdir(parents=True)
                path.touch()

            def complete(argv, *, cwd, env, pass_fds, **kwargs):
                name, = json.loads(env['GATEWAY_SELECTED_TESTS'])
                self.assertEqual(cwd, root.joinpath(*Path(name).parts[:2]))
                nonce = argv[-1].split(':', 1)[1]
                record = {'nonce': nonce, 'cases': [
                    {'file': name, 'classname': 'sample', 'name': 'test_sample', 'outcomes': []},
                ]}
                os.write(pass_fds[0], json.dumps(record).encode())
                return subprocess.CompletedProcess(argv, 0)

            with patch('checks.pair.monotonic', side_effect=[10, 11, 811]), \
                    patch('checks.pair.subprocess.run', side_effect=complete) as run:
                xml = scratch / 'merged.xml'
                self.assertEqual(run_suite(root, xml, test_command(SOV_REPO), paths, repo=SOV_REPO), set())
            self.assertEqual([call.kwargs['timeout'] for call in run.call_args_list], [899, 99])
            self.assertEqual(test_counts(xml), Counter(paths))

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_package_timeouts_report_context_without_writing_xml(self):
        with legacy_sov_target(), tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory).resolve()
            root = scratch / 'head'
            paths = ['packages/a/tests/test_sample.py', 'packages/b/tests/test_sample.py']
            for name in paths:
                path = root / name
                path.parent.mkdir(parents=True)
                path.touch()

            def complete(argv, *, env, pass_fds, **kwargs):
                name, = json.loads(env['GATEWAY_SELECTED_TESTS'])
                nonce = argv[-1].split(':', 1)[1]
                record = {'nonce': nonce, 'cases': [
                    {'file': name, 'classname': 'sample', 'name': 'test_sample', 'outcomes': []},
                ]}
                os.write(pass_fds[0], json.dumps(record).encode())
                return subprocess.CompletedProcess(argv, 0)

            for package, times, used, done, process in (
                ('b', [10, 11, 911, 911], 901, 1, complete),
                ('a', [10, 11, 910], 900, 0, subprocess.TimeoutExpired(['runner'], 899)),
            ):
                with self.subTest(package=package):
                    xml = scratch / f'{package}.xml'
                    with patch('checks.pair.monotonic', side_effect=times), \
                            patch('checks.pair.subprocess.run', side_effect=process) as run:
                        with self.assertRaises(RuntimeError) as error:
                            run_suite(root, xml, test_command(SOV_REPO), paths, repo=SOV_REPO)
                    self.assertEqual(str(error.exception), (
                        f'head: package {package} timed out '
                        f'(side cap 900 s, {used} s used; {done} of 2 packages done): FAILED'
                    ))
                    run.assert_called_once()
                    self.assertFalse(xml.exists())

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_pair_returns_failure_for_a_package_timeout(self):
        with legacy_sov_target(), tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory).resolve()
            base, head = scratch / 'base', scratch / 'head'
            name = 'packages/a/tests/test_sample.py'
            path = base / name
            path.parent.mkdir(parents=True)
            path.touch()

            timeout = subprocess.TimeoutExpired(['runner'], 899)
            with patch('checks.pair.selected_test_files', return_value=[name]), \
                    patch('checks.pair.monotonic', side_effect=[10, 11, 910]), \
                    patch('checks.pair.subprocess.run', side_effect=timeout), \
                    redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(pair_main(base, head, SOV_REPO, 'a' * 40, 'b' * 40, ''), 2)
            self.assertEqual(errors.getvalue(), (
                'base: package a timed out (side cap 900 s, 900 s used; 0 of 1 packages done): FAILED\n'
            ))

    @unittest.skipUnless(hasattr(os, 'memfd_create') and find_spec('pytest') is not None,
                         'requires Linux and pytest')
    def test_package_deselect_and_root_hooks_apply_and_new_red_fails_pair(self):
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory).resolve()
            trusted = scratch / 'trusted'
            checks = trusted / 'checks'
            checks.mkdir(parents=True)
            for name in ('__init__.py', 'pytest_junit.py', 'targets.py'):
                shutil.copyfile(CHECKS_ROOT / 'checks' / name, checks / name)
            command = [sys.executable, '-I', '-B', str(checks / 'pytest_junit.py'), '{junit}']
            config = trusted / 'repos/example-org__program.toml'
            config.parent.mkdir()
            config.write_text(
                f'[test]\ncommand = {json.dumps(command)}\n'
                '[test.packages.alpha]\n'
                'deselect = ["tests/test_same.py::test_excluded"]\n'
                '[test.packages.unselected]\nplugins = ["gateway_plugin_that_must_not_load"]\n'
                '[protected]\npaths = []\n'
                '[runner]\nlabel = "gateway"\n'
                '[approvals]\ndir = "approvals/example-org__program"\n',
                encoding='utf-8',
            )
            base, head = scratch / 'base', scratch / 'head'
            alpha, omega = [f'packages/{package}/tests/test_same.py' for package in ('alpha', 'omega')]
            for name in (alpha, omega):
                (base / name).parent.mkdir(parents=True)
            (base / 'conftest.py').write_text(
                'import os\n'
                'import pytest\n'
                'def pytest_plugin_registered(plugin, manager):\n'
                '    if isinstance(plugin, pytest.Config):\n'
                '        os.environ["GATEWAY_ROOT_HOOK_RAN"] = "1"\n',
                encoding='utf-8',
            )
            (base / 'packages/alpha/conftest.py').write_text(
                'import os\nassert os.environ["GATEWAY_ROOT_HOOK_RAN"] == "1"\n',
                encoding='utf-8',
            )
            (base / 'packages/alpha/pyproject.toml').write_text('invalid TOML\n', encoding='utf-8')
            (base / alpha).write_text(
                'from pathlib import Path\n'
                'def test_selected(pytestconfig):\n'
                '    assert pytestconfig.rootpath == Path.cwd()\n'
                '    assert Path(pytestconfig.getoption("confcutdir")) == Path.cwd()\n'
                '    assert Path.cwd().name == "alpha"\n'
                'def test_excluded(): assert False\n',
                encoding='utf-8',
            )
            (base / omega).write_text(
                'def test_selected(pytestconfig):\n'
                '    assert pytestconfig.getini("testpaths") == ["tests"]\n',
                encoding='utf-8',
            )
            shutil.copytree(base, head)
            (head / omega).write_text('def test_selected(): assert False\n', encoding='utf-8')
            xml = scratch / 'merged.xml'
            repo = 'example-org/program'
            with patch('checks.targets.CHECKS_ROOT', trusted):
                self.assertEqual(run_suite(head, xml, command, [alpha, omega], repo=repo), {
                    f'{omega}::test_selected',
                })
                self.assertEqual(test_counts(xml), Counter({alpha: 1, omega: 1}))
                with patch('checks.pair.selected_test_files', return_value=[alpha, omega]):
                    self.assertEqual(pair_main(base, head, repo, 'a' * 40, 'b' * 40, ''), 1)


@unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
class OfflineUv(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.scratch / 'head'
        self.bin = self.scratch / 'uv'
        self.bin.touch()
        self.bin.chmod(0o700)
        self.cache = self.scratch / 'uv-cache'
        self.cache.mkdir()
        self.python = Path(sys.executable)
        self.config = replace(load_target(SOV_REPO), uv=UvSettings(self.bin, self.cache, self.python))
        self.enterContext(patch('checks.pair.load_target', return_value=self.config))
        self.paths = {}
        for name in ('sov-agent', 'sov-qual', 'sov-works'):
            relative = f'packages/{name}/tests/test_sample.py'
            path = self.root / relative
            path.parent.mkdir(parents=True)
            path.touch()
            self.paths[name] = relative
        (self.root / 'pyproject.toml').touch()
        (self.root / 'uv.lock').touch()

    def test_uv_argv_environment_and_working_directories(self):
        variants = (
            ('sov-agent', self.root, ['--package', 'sov-agent', '--extra', 'dev']),
            ('sov-qual', self.root, ['--package', 'sov-qual', '--extra', 'test']),
            ('sov-works', self.root, ['--package', 'sovereignworks', '--extra', 'test']),
        )
        for name, cwd, flags in variants:
            with self.subTest(package=name), patch('checks.pair.subprocess.Popen') as popen, \
                    patch.dict(os.environ, {'UV_NO_SYNC': '1', 'UV_CACHE_DIR': '/ambient-cache'}):
                path = self.paths[name]
                xml = self.scratch / f'{name}.xml'

                def complete(*, timeout):
                    argv, = popen.call_args.args
                    fd, = popen.call_args.kwargs['pass_fds']
                    _, nonce = argv[-1].split(':', 1)
                    record = {'nonce': nonce, 'cases': [
                        {'file': path, 'classname': 'sample', 'name': 'test_sample', 'outcomes': []},
                    ]}
                    os.write(fd, json.dumps(record).encode())
                    return 0

                popen.return_value.__enter__.return_value.wait.side_effect = complete
                self.assertEqual(run_suite(self.root, xml, self.config.command, [path], repo=SOV_REPO), set())
                popen.assert_called_once()
                argv, = popen.call_args.args
                self.assertEqual(argv[:-1], [
                    str(self.bin), 'run', '--offline', '--frozen', '--no-config', '--no-default-groups',
                    '--python', str(self.python), *flags, '--', 'python', '-I', '-B',
                    str(CHECKS_ROOT / 'checks/pytest_junit.py'),
                ])
                self.assertEqual(popen.call_args.kwargs['cwd'], cwd)
                env = popen.call_args.kwargs['env']
                self.assertEqual(env['GATEWAY_PYTEST_PACKAGE_DIR'], str(self.root / 'packages' / name))
                self.assertEqual(env['GATEWAY_SELECTED_TESTS'], json.dumps([path]))
                self.assertEqual(env['UV_OFFLINE'], '1')
                self.assertEqual(env['UV_CACHE_DIR'], str(self.cache))
                self.assertEqual(env['UV_PYTHON'], str(self.python))
                self.assertEqual(env['UV_PYTHON_DOWNLOADS'], 'never')
                self.assertEqual(env['UV_NO_CONFIG'], '1')
                self.assertEqual(env['UV_PYTHON_PREFERENCE'], 'only-system')
                self.assertNotIn('UV_NO_SYNC', env)
                self.assertFalse(Path(env['UV_PROJECT_ENVIRONMENT']).is_relative_to(self.root))
                self.assertEqual(test_counts(xml), Counter({path: 1}))

    def test_missing_uv_binary_fails_before_launch(self):
        self.bin.unlink()
        xml = self.scratch / 'missing-bin.xml'
        with patch('checks.pair.subprocess.Popen') as popen, patch('checks.pair.subprocess.run') as run:
            with self.assertRaisesRegex(RuntimeError, r'head: package sov-agent: uv binary missing'):
                run_suite(self.root, xml, self.config.command, [self.paths['sov-agent']], repo=SOV_REPO)
        popen.assert_not_called()
        run.assert_not_called()
        self.assertFalse(xml.exists())

    def test_missing_uv_cache_fails_before_launch(self):
        self.cache.rmdir()
        xml = self.scratch / 'missing-cache.xml'
        with patch('checks.pair.subprocess.Popen') as popen, patch('checks.pair.subprocess.run') as run:
            with self.assertRaisesRegex(RuntimeError, r'head: package sov-qual: uv cache directory missing'):
                run_suite(self.root, xml, self.config.command, [self.paths['sov-qual']], repo=SOV_REPO)
        popen.assert_not_called()
        run.assert_not_called()
        self.assertFalse(xml.exists())

    def test_standalone_requires_its_own_lockfile(self):
        package = self.root / 'packages/demo'
        path = 'packages/demo/tests/test_sample.py'
        (self.root / path).parent.mkdir(parents=True)
        (self.root / path).touch()
        (package / 'pyproject.toml').touch()
        settings = replace(
            self.config.packages['sov-works'], uv_package='demo', uv_extras=(), uv_project='standalone',
        )
        config = replace(self.config, packages={**self.config.packages, 'demo': settings})
        xml = self.scratch / 'missing-lock.xml'
        with patch('checks.pair.load_target', return_value=config), \
                patch('checks.pair.subprocess.Popen') as popen:
            with self.assertRaisesRegex(RuntimeError, r'package demo: uv project file missing: .*uv\.lock'):
                run_suite(self.root, xml, config.command, [path], repo=SOV_REPO)
        popen.assert_not_called()
        self.assertFalse(xml.exists())

    def test_uv_startup_exit_without_a_stream_fails_without_fallback(self):
        xml = self.scratch / 'startup.xml'
        with patch('checks.pair.subprocess.Popen') as popen, patch('checks.pair.subprocess.run') as run:
            popen.return_value.__enter__.return_value.wait.return_value = 2
            with self.assertRaisesRegex(RuntimeError, r'package sov-qual: .*no usable result stream \(exit 2\)'):
                run_suite(self.root, xml, self.config.command, [self.paths['sov-qual']], repo=SOV_REPO)
        popen.assert_called_once()
        run.assert_not_called()
        self.assertFalse(xml.exists())

    def test_uv_timeout_kills_the_process_group_and_reports_the_package(self):
        xml = self.scratch / 'timeout.xml'
        with patch('checks.pair.monotonic', side_effect=[10, 11, 910]), \
                patch('checks.pair.subprocess.Popen') as popen, patch('checks.pair.os.killpg') as killpg:
            process = popen.return_value.__enter__.return_value
            process.pid = 123
            process.wait.side_effect = subprocess.TimeoutExpired(['uv'], 899)
            with self.assertRaises(PackageTimeout) as error:
                run_suite(self.root, xml, self.config.command, [self.paths['sov-agent']], repo=SOV_REPO)
        self.assertTrue(popen.call_args.kwargs['start_new_session'])
        process.wait.assert_called_once_with(timeout=899)
        killpg.assert_called_once_with(123, signal.SIGKILL)
        self.assertEqual(str(error.exception), (
            'head: package sov-agent timed out (side cap 900 s, 900 s used; 0 of 1 packages done): FAILED'
        ))
        self.assertFalse(xml.exists())


class FirstUseWorkflow(unittest.TestCase):
    def test_caller_and_reusable_workflow_use_the_reviewed_pin(self):
        root = Path(__file__).resolve().parents[1]
        workflow = root / '.github/workflows/sov-firstuse.yml'
        text = workflow.read_text(encoding='utf-8')
        self.assertIn('      checks_sha:\n        required: true\n        type: string', text)
        self.assertIn('CHECKS_SHA: ${{ inputs.checks_sha }}', text)
        self.assertIn('trusted_sha=$CHECKS_SHA', text)
        self.assertNotIn('__FIRST_USE_CHECKS_SHA__', text)
        caller = root.parent / 'gateway-sandbox/.github/workflows/sov-firstuse.yml'
        if caller.is_file():
            lines = caller.read_text(encoding='utf-8').splitlines()
            self.assertIn('  report:', lines)
            ref = next(line.split('@', 1)[1] for line in lines if line.strip().startswith('uses:'))
            value = next(line.split(':', 1)[1].strip().strip("'") for line in lines
                         if line.strip().startswith('checks_sha:'))
            self.assertEqual(ref, value)

