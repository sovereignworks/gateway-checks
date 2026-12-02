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
from .pair import OUTPUT_TAIL_BYTES, OUTPUT_TAIL_LINES
from .pair import BoundedOutputCapture, OUTPUT_CAPTURE_BYTES, env_redactions
from .pair import redact_values
from .pytest_junit import (
    configure_environment, group_test_files, main as pytest_main, package_source_paths, pytest_argv, pytest_settings,
    reject_package_metadata, runner_plugins, selected_files, validate_collection, write_ini,
)


SOV_REPO = 'sovereignworks/sov'


def legacy_sov_target():
    return patch('checks.pair.load_target', return_value=replace(load_target(SOV_REPO), uv=None))


def git_in(root, *args):
    env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
    return subprocess.check_output(
        ['git', '-C', str(root), '-c', 'user.name=Gateway Test',
         '-c', 'user.email=gateway@example.invalid', *args],
        env=env, text=True, timeout=10,
    ).strip()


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
        extras = {'sov-agent': ('dev', 'server'), 'sov-agile': ('dev', 'server', 'mcp-test'), 'sov-build': ('dev', 'server'), 'sov-env': ('dev', 'server', 'lite'), 'sov-jobs': ('store', 'native-v2', 'dev', 'postgres'), 'sov-qual': ('test',), 'sov-works': ('test',)}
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
        self.assertEqual(config['test']['plugins'], [])
        self.assertEqual(config['test']['packages']['sov-agile']['plugins'], ['pytest_timeout'])
        self.assertEqual(config['test']['packages']['sov-ops']['plugins'], ['pytest_timeout'])
        target = load_target(SOV_REPO)
        self.assertEqual(target.plugins, ())
        self.assertEqual(target.packages['sov-agile'].plugins, ('pytest_timeout',))
        self.assertEqual(target.packages['sov-ops'].plugins, ('pytest_timeout',))
        self.assertEqual(target.packages['sov-works'].plugins, ())
        for name, settings in target.packages.items():
            with self.subTest(package=name):
                expected_plugins = (
                    ('pytest_timeout',) if name == 'sov-agile' or name == 'sov-ops' else ()
                )
                self.assertEqual(settings.plugins, expected_plugins)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self.assertEqual(pytest_settings(target, root, root / 'packages/sov-agile')[2], ('pytest_timeout',))
            self.assertEqual(pytest_settings(target, root, root / 'packages/sov-works')[2], ())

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

    def test_test_selection_is_validated(self):
        self.assertEqual(self.example_config(test='select = "all"\n').select, 'all')
        self.assertEqual(load_target(REPO).select, 'all')
        self.assertEqual(load_target(SOV_REPO).select, 'changed-packages')
        for setting in ('"unknown"', '["all"]', '"changed-packages"'):
            with self.subTest(setting=setting), self.assertRaisesRegex(TargetConfigError, r'test\.select'):
                self.example_config(test=f'select = {setting}\n')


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
            git_in(root, 'init', '-q')
            for name in ('example.dist-info', 'example.egg-info'):
                with self.subTest(name=name):
                    tracked = parent / name / 'METADATA'
                    tracked.parent.mkdir()
                    tracked.write_text('Name: example\n', encoding='utf-8')
                    reject_package_metadata(root)
                    relative = tracked.relative_to(root).as_posix()
                    git_in(root, 'add', '-f', '--', relative)
                    with self.assertRaisesRegex(ValueError, 'checkout contains tracked package metadata') as error:
                        reject_package_metadata(root)
                    self.assertIn(relative, str(error.exception))
                    git_in(root, 'rm', '-q', '--cached', '--', relative)
                    tracked.unlink()
                    tracked.parent.rmdir()
            reject_package_metadata(root)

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
            self.enterContext(patch('checks.pair.reject_package_metadata'))
            self.enterContext(patch('checks.pair.changed_packages', return_value=None))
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
                self.enterContext(patch('checks.pair.reject_package_metadata'))
                with patch('checks.pair.selected_test_files', return_value=[alpha, omega]):
                    self.assertEqual(pair_main(base, head, repo, 'a' * 40, 'b' * 40, ''), 1)

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_sandbox_pair_keeps_all_selection_without_package_metadata_checks(self):
        self.assertEqual(load_target(REPO).select, 'all')
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            base, head = scratch / 'base', scratch / 'head'
            test = 'import unittest\nclass Sample(unittest.TestCase):\n    def test_one(self): pass\n'
            for root in (base, head):
                (root / 'tests').mkdir(parents=True)
                (root / 'tests/test_sample.py').write_text(test, encoding='utf-8')
            with patch('checks.pair.reject_package_metadata') as reject, \
                    patch('checks.pair.changed_packages') as changed:
                self.assertEqual(pair_main(base, head, REPO, 'a' * 40, 'b' * 40, ''), 0)
            reject.assert_not_called()
            changed.assert_not_called()


class ChangedPackageSelection(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.base = self.scratch / 'base'
        self.head = self.scratch / 'head'
        self.agent = 'packages/sov-agent/tests/test_agent.py'
        self.common = 'packages/sov-common/tests/test_common.py'
        self.head.mkdir()
        git_in(self.head, 'init', '-q')
        for relative in (self.agent, self.common):
            path = self.head / relative
            path.parent.mkdir(parents=True)
            path.write_text('def test_pass(): pass\n', encoding='utf-8')
        self.write_project('sov-agent', 'sov-agent')
        self.write_project('sov-common', 'sov-common')
        (self.head / 'uv.lock').write_text('base lock\n', encoding='utf-8')
        self.set_base('base')

    def write_project(self, package, name, dependencies=()):
        manifest = self.head / 'packages' / package / 'pyproject.toml'
        manifest.parent.mkdir(parents=True, exist_ok=True)
        deps = ', '.join(json.dumps(dep) for dep in dependencies)
        manifest.write_text(
            f'[project]\nname = {json.dumps(name)}\ndependencies = [{deps}]\n',
            encoding='utf-8',
        )

    def commit(self, message):
        git_in(self.head, 'add', '-A')
        git_in(self.head, 'commit', '-qm', message, '--allow-empty')
        return git_in(self.head, 'rev-parse', 'HEAD')

    def set_base(self, message):
        self.base_sha = self.commit(message)
        if self.base.exists():
            shutil.rmtree(self.base)
        shutil.copytree(self.head, self.base)

    def prepare_dependency_base(self):
        qual = 'packages/sov-qual/tests/test_qual.py'
        path = self.head / qual
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('def test_pass(): pass\n', encoding='utf-8')
        self.write_project('sov-common', 'sov-common')
        self.write_project('sov-agent', 'sov-agent', dependencies=('sov-common>=0.1',))
        self.write_project('sov-qual', 'sov-qual', dependencies=('sov_agent[dev]',))
        self.set_base('dependency graph base')
        return qual

    def record_selection(self, root, xml, command, selected, *, repo):
        cases = ''.join(
            f'<testcase file="{name}" classname="sample" name="test_pass"/>'
            for name in selected
        )
        xml.write_text(
            f'<?xml version="1.0" encoding="utf-8"?><testsuite tests="{len(selected)}">{cases}</testsuite>',
            encoding='utf-8',
        )
        return set()

    def compare(self, head_sha):
        return pair_main(self.base, self.head, SOV_REPO, self.base_sha, head_sha, '')

    def test_candidate_tracked_metadata_fails_before_either_suite(self):
        name = 'packages/sov-agent/sov_agent.egg-info/PKG-INFO'
        (self.head / name).parent.mkdir()
        (self.head / name).write_text('Name: sov-agent\n', encoding='utf-8')
        git_in(self.head, 'add', '-f', '--', name)
        sha = self.commit('candidate metadata')
        with patch('checks.pair.run_suite') as run:
            with self.assertRaisesRegex(ValueError, 'head: checkout contains tracked package metadata') as error:
                self.compare(sha)
        self.assertIn(name, str(error.exception))
        run.assert_not_called()

    def test_sov_common_diff_selects_only_sov_common_on_both_sides(self):
        (self.head / 'packages/sov-common/common.py').touch()
        sha = self.commit('common code')
        with patch('checks.pair.run_suite', side_effect=self.record_selection) as run:
            self.assertEqual(self.compare(sha), 0)
        self.assertEqual([call.args[3] for call in run.call_args_list], [[self.common], [self.common]])
        self.assertEqual([call.args[0] for call in run.call_args_list], [self.base, self.head])

    def test_common_diff_selects_direct_and_transitive_dependents(self):
        qual = self.prepare_dependency_base()
        (self.head / 'packages/sov-common/common.py').touch()
        sha = self.commit('common code')
        expected = [self.agent, self.common, qual]
        with patch('checks.pair.run_suite', side_effect=self.record_selection) as run:
            self.assertEqual(self.compare(sha), 0)
        self.assertEqual([call.args[3] for call in run.call_args_list], [expected, expected])

    def test_dependency_graph_read_failure_selects_all_packages(self):
        (self.head / 'packages/sov-agent/pyproject.toml').write_text('invalid TOML\n', encoding='utf-8')
        self.set_base('unreadable workspace graph')
        (self.head / 'packages/sov-common/common.py').touch()
        sha = self.commit('common code')
        all_tests = [self.agent, self.common]
        with patch('checks.pair.run_suite', side_effect=self.record_selection) as run, \
                redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.compare(sha), 0)
        self.assertEqual([call.args[3] for call in run.call_args_list], [all_tests, all_tests])
        self.assertIn('selecting all packages', errors.getvalue())

    def test_head_pyproject_edit_uses_base_dependency_graph(self):
        qual = self.prepare_dependency_base()
        self.write_project('sov-common', 'renamed-common')
        sha = self.commit('rename common project')
        expected = [self.agent, self.common, qual]
        with patch('checks.pair.run_suite', side_effect=self.record_selection) as run:
            self.assertEqual(self.compare(sha), 0)
        self.assertEqual([call.args[3] for call in run.call_args_list], [expected, expected])

    def test_root_uv_lock_diff_selects_all_packages_on_both_sides(self):
        (self.head / 'uv.lock').write_text('lock change\n', encoding='utf-8')
        sha = self.commit('root lock')
        all_tests = [self.agent, self.common]
        with patch('checks.pair.run_suite', side_effect=self.record_selection) as run:
            self.assertEqual(self.compare(sha), 0)
        self.assertEqual([call.args[3] for call in run.call_args_list], [all_tests, all_tests])

    def test_selected_files_present_on_only_one_side_are_reported(self):
        added = 'packages/sov-common/tests/test_added.py'
        (self.head / self.common).rename(self.head / added)
        sha = self.commit('replace common test')
        with patch('checks.pair.run_suite', side_effect=self.record_selection) as run, \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.compare(sha), 1)
        self.assertEqual([call.args[3] for call in run.call_args_list], [[self.common], [added]])
        self.assertIn(f'TEST COUNT DROP: {self.common!r}: 1 -> 0', output.getvalue())
        self.assertIn(f'CANDIDATE-ONLY TEST FILE: {added!r}', output.getvalue())

    def test_removing_a_packages_last_test_still_reports_a_count_drop(self):
        (self.head / self.common).unlink()
        sha = self.commit('remove common test')

        def run_side(root, xml, command, selected, *, repo):
            runner = self.record_selection if root == self.base else run_suite
            return runner(root, xml, command, selected, repo=repo)

        with patch('checks.pair.run_suite', side_effect=run_side) as run, \
                patch('checks.pair.run_command') as launch, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.compare(sha), 1)
        self.assertEqual([call.args[3] for call in run.call_args_list], [[self.common], []])
        self.assertIn(f'TEST COUNT DROP: {self.common!r}: 1 -> 0', output.getvalue())
        launch.assert_not_called()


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
            ('sov-agent', self.root, ['--package', 'sov-agent', '--extra', 'dev', '--extra', 'server']),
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

    @unittest.skipUnless(
        find_spec('pytest') is not None and find_spec('pytest_timeout') is not None,
        'requires pytest and the SOV-configured pytest-timeout plugin',
    )
    def test_build_time_egg_info_is_allowed_by_the_pytest_adapter(self):
        path = self.paths['sov-agent']
        metadata = self.root / 'packages/sov-agent/sov_agent.egg-info/PKG-INFO'
        (self.root / path).write_text('def test_pass(): pass\n', encoding='utf-8')
        git_in(self.root, 'init', '-q')
        git_in(self.root, 'add', '--', path)
        self.assertFalse(metadata.exists())
        reject_package_metadata(self.root)

        def build_then_run(argv, timeout, *, env, **kwargs):
            metadata.parent.mkdir()
            metadata.write_text('Name: sov-agent\n', encoding='utf-8')
            python_args = argv[argv.index('--') + 2:]
            return subprocess.run(
                [sys.executable, *python_args], timeout=timeout,
                env={**env, 'UV_PROJECT_ENVIRONMENT': sys.prefix}, **kwargs,
            ).returncode

        xml = self.scratch / 'build-time.xml'
        with patch('checks.pair.run_uv_process', side_effect=build_then_run):
            self.assertEqual(run_suite(self.root, xml, self.config.command, [path], repo=SOV_REPO), set())
        self.assertTrue(metadata.is_file())
        self.assertEqual(git_in(self.root, 'ls-files', '--', metadata.relative_to(self.root).as_posix()), '')
        self.assertEqual(test_counts(xml), Counter({path: 1}))

    def test_unusable_result_stream_includes_a_bounded_combined_output_tail(self):
        path = self.paths['sov-agent']
        color_error = b'\x1b[31mstderr: editable build failed\x1b[0m\n'
        line_output = b''.join(f'line {n}\n'.encode() for n in range(60)) + b'stdout: build\n' + color_error
        byte_output = b'outside byte cap: ' + (b'x' * (OUTPUT_TAIL_BYTES * 2)) + b'\n' + color_error
        for name, output, payload in (('lines', line_output, b''), ('bytes', byte_output, b'{')):
            with self.subTest(cap=name), patch('checks.pair.subprocess.Popen') as popen:
                xml = self.scratch / f'{name}.xml'

                def fail(*, timeout):
                    kwargs = popen.call_args.kwargs
                    self.assertEqual(kwargs['stderr'], subprocess.STDOUT)
                    log = kwargs['stdout']
                    self.assertEqual(Path(log.name).parent, Path(kwargs['env']['HOME']))
                    os.write(log.fileno(), output)
                    os.write(kwargs['pass_fds'][0], payload)
                    return 1

                popen.return_value.__enter__.return_value.wait.side_effect = fail
                with self.assertRaisesRegex(RuntimeError, r'package sov-agent: .*no usable result stream \(exit 1\)') as error:
                    run_suite(self.root, xml, self.config.command, [path], repo=SOV_REPO)
                tail = str(error.exception).split('\n', 1)[1]
                self.assertNotIn('\x1b', tail)
                self.assertEqual(tail.splitlines()[-1], 'stderr: editable build failed')
                self.assertLessEqual(len(tail.encode()), OUTPUT_TAIL_BYTES)
                if name == 'lines':
                    self.assertEqual(len(tail.splitlines()), OUTPUT_TAIL_LINES)
                    self.assertEqual(tail.splitlines()[0], 'line 22')
                    self.assertEqual(tail.splitlines()[-2], 'stdout: build')
                else:
                    self.assertNotIn('outside byte cap', tail)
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


class Round4Hardening(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.base = self.scratch / 'base'
        self.head = self.scratch / 'head'
        self.agent = 'packages/sov-agent/tests/test_agent.py'
        self.common = 'packages/sov-common/tests/test_common.py'
        self.head.mkdir()
        git_in(self.head, 'init', '-q')
        for relative in (self.agent, self.common):
            path = self.head / relative
            path.parent.mkdir(parents=True)
            path.write_text('def test_pass(): pass\n', encoding='utf-8')
        self.write_manifest('sov-agent', '[project]\nname = "sov-agent"\ndependencies = []\n')
        self.write_manifest('sov-common', '[project]\nname = "sov-common"\ndependencies = []\n')
        self.set_base('base')

    def write_manifest(self, package, content):
        manifest = self.head / 'packages' / package / 'pyproject.toml'
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(content, encoding='utf-8')

    def commit(self, message):
        git_in(self.head, 'add', '-A')
        git_in(self.head, 'commit', '-qm', message, '--allow-empty')
        return git_in(self.head, 'rev-parse', 'HEAD')

    def set_base(self, message):
        self.base_sha = self.commit(message)
        if self.base.exists():
            shutil.rmtree(self.base)
        shutil.copytree(self.head, self.base)

    def record_selection(self, root, xml, command, selected, *, repo):
        cases = ''.join(
            f'<testcase file="{name}" classname="sample" name="test_pass"/>'
            for name in selected
        )
        xml.write_text(
            f'<?xml version="1.0" encoding="utf-8"?><testsuite tests="{len(selected)}">{cases}</testsuite>',
            encoding='utf-8',
        )
        return set()

    def uv_fixture(self):
        root = self.scratch / 'uv-head'
        bin_path = self.scratch / 'uv'
        bin_path.touch()
        bin_path.chmod(0o700)
        cache = self.scratch / 'uv-cache'
        cache.mkdir(exist_ok=True)
        path = 'packages/sov-agent/tests/test_sample.py'
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).touch()
        (root / 'pyproject.toml').touch()
        (root / 'uv.lock').touch()
        config = replace(load_target(SOV_REPO), uv=UvSettings(bin_path, cache, Path(sys.executable)))
        return root, path, cache, config

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_failure_tail_redacts_env_values_and_drops_assignments(self):
        root, path, cache, config = self.uv_fixture()
        lang_secret = 'secret-lang-token-42'
        parent_secret = 'parent-secret-token-99'
        output = (
            b'SHORT_VAR=12345\n'
            b'CHILD_ASSIGNED=leaked_value\n'
            b'  export EXPORTED_SECRET=also_leaked\n'
            + f'failed with {lang_secret} and {parent_secret}\n'.encode()
            + f'cache dir was {cache}\n'.encode()
            + b'short token 12345 remains visible\n'
        )
        xml = self.scratch / 'redact-fail.xml'
        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, {
                    'PATH': '/usr/bin:/bin',
                    'LANG': lang_secret,
                    'GATEWAY_PARENT_SECRET': parent_secret,
                    'SHORT_VAR': '12345',
                }, clear=True), \
                patch('checks.pair.subprocess.Popen') as popen:
            def fail(*, timeout):
                os.write(popen.call_args.kwargs['stdout'].fileno(), output)
                return 1

            popen.return_value.__enter__.return_value.wait.side_effect = fail
            with self.assertRaises(RuntimeError) as error:
                run_suite(root, xml, config.command, [path], repo=SOV_REPO)
        message = str(error.exception)
        self.assertIn('<env:LANG>', message)
        self.assertIn('<env:GATEWAY_PARENT_SECRET>', message)
        self.assertIn('<env:UV_CACHE_DIR>', message)
        self.assertIn('short token 12345 remains visible', message)
        for leaked in (
            lang_secret, parent_secret, str(cache),
            'SHORT_VAR=', 'CHILD_ASSIGNED=', 'EXPORTED_SECRET=',
        ):
            self.assertNotIn(leaked, message)

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_timeout_tail_redacts_env_values_and_drops_assignments(self):
        root, path, cache, config = self.uv_fixture()
        lang_secret = 'timeout-lang-secret-77'
        parent_secret = 'timeout-parent-secret-88'
        output = (
            b'SECRET_LINE=do_not_publish\n'
            + f'timed out reading {lang_secret} and {parent_secret} in {cache}\n'.encode()
        )
        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, {'LANG': lang_secret, 'GATEWAY_PARENT_SECRET': parent_secret}), \
                patch('checks.pair.monotonic', side_effect=[10, 11, 910]), \
                patch('checks.pair.subprocess.Popen') as popen, \
                patch('checks.pair.os.killpg'):
            process = popen.return_value.__enter__.return_value
            process.pid = 456

            def timeout_uv(*, timeout):
                os.write(popen.call_args.kwargs['stdout'].fileno(), output)
                raise subprocess.TimeoutExpired(['uv'], timeout)

            process.wait.side_effect = timeout_uv
            with self.assertRaises(PackageTimeout) as error:
                run_suite(root, self.scratch / 'timeout-uv.xml', config.command, [path], repo=SOV_REPO)
        message = str(error.exception)
        self.assertIn('<env:LANG>', message)
        self.assertIn('<env:GATEWAY_PARENT_SECRET>', message)
        self.assertIn('<env:UV_CACHE_DIR>', message)
        for leaked in (lang_secret, parent_secret, str(cache), 'SECRET_LINE='):
            self.assertNotIn(leaked, message)

        with legacy_sov_target(), \
                patch.dict(os.environ, {'LANG': lang_secret, 'GATEWAY_PARENT_SECRET': parent_secret}), \
                patch('checks.pair.monotonic', side_effect=[10, 11, 910]), \
                patch('checks.pair.subprocess.run') as run:
            def timeout_run(*args, **kwargs):
                os.write(kwargs['stdout'].fileno(), output)
                raise subprocess.TimeoutExpired(['pytest'], kwargs['timeout'])

            run.side_effect = timeout_run
            with self.assertRaises(PackageTimeout) as legacy_error:
                run_suite(root, self.scratch / 'timeout-legacy.xml', config.command, [path], repo=SOV_REPO)
        legacy_message = str(legacy_error.exception)
        self.assertIn('<env:LANG>', legacy_message)
        self.assertIn('<env:GATEWAY_PARENT_SECRET>', legacy_message)
        for leaked in (lang_secret, parent_secret, 'SECRET_LINE='):
            self.assertNotIn(leaked, legacy_message)

    def test_extra_and_group_dependencies_select_dependents_when_common_changes(self):
        qual = 'packages/sov-qual/tests/test_qual.py'
        (self.head / qual).parent.mkdir(parents=True, exist_ok=True)
        (self.head / qual).write_text('def test_pass(): pass\n', encoding='utf-8')
        variants = (
            (
                'optional-dependencies',
                '[project]\nname = "sov-agent"\ndependencies = []\n'
                '[project.optional-dependencies]\ndev = ["SOV_Common>=0.1"]\n',
                '[project]\nname = "sov-qual"\n'
                '[project.optional-dependencies]\ntest = ["sov.agent"]\n',
            ),
            (
                'dependency-groups',
                '[project]\nname = "sov-agent"\ndependencies = []\n'
                '[dependency-groups]\nlint = ["ruff>=0.1"]\n'
                'dev = [{include-group = "lint"}, "SOV_Common>=0.1"]\n',
                '[project]\nname = "sov-qual"\n'
                '[dependency-groups]\ntest = ["sov_agent"]\n',
            ),
        )
        for label, agent_manifest, qual_manifest in variants:
            with self.subTest(source=label):
                self.write_manifest('sov-agent', agent_manifest)
                self.write_manifest('sov-qual', qual_manifest)
                self.set_base(f'base {label}')
                (self.head / 'packages/sov-common/common.py').write_text(f'{label!r}\n', encoding='utf-8')
                sha = self.commit(f'touch common for {label}')
                expected = [self.agent, self.common, qual]
                with patch('checks.pair.run_suite', side_effect=self.record_selection) as run:
                    self.assertEqual(pair_main(self.base, self.head, SOV_REPO, self.base_sha, sha, ''), 0)
                self.assertEqual([call.args[3] for call in run.call_args_list], [expected, expected])

    def test_root_helper_change_selects_all_packages(self):
        all_tests = [self.agent, self.common]
        for relative in ('shared_helper.py', 'scripts/helper.py', 'packages/root_helper.py'):
            with self.subTest(path=relative):
                target = self.head / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('VALUE = 1\n', encoding='utf-8')
                sha = self.commit(f'change {relative}')
                with patch('checks.pair.run_suite', side_effect=self.record_selection) as run:
                    self.assertEqual(pair_main(self.base, self.head, SOV_REPO, self.base_sha, sha, ''), 0)
                self.assertEqual([call.args[3] for call in run.call_args_list], [all_tests, all_tests])
                self.set_base(f'reset after {relative}')

    def test_docs_only_change_selects_none_and_passes_explicitly(self):
        self.assertEqual(load_target(SOV_REPO).no_test_paths, ('**/*.md', 'docs/**'))
        for relative in ('README.md', 'docs/guide.txt', 'packages/sov-agent/NOTES.md'):
            with self.subTest(path=relative):
                target = self.head / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('documentation update\n', encoding='utf-8')
                sha = self.commit(f'docs {relative}')
                with patch('checks.pair.run_suite') as run, redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(pair_main(self.base, self.head, SOV_REPO, self.base_sha, sha, ''), 0)
                run.assert_not_called()
                self.assertIn('no tests needed: docs-only', output.getvalue())
                self.set_base(f'reset after {relative}')

        (self.head / 'docs/extra.md').parent.mkdir(parents=True, exist_ok=True)
        (self.head / 'docs/extra.md').write_text('doc with code\n', encoding='utf-8')
        (self.head / 'packages/sov-common/common.py').write_text('X = 1\n', encoding='utf-8')
        mixed_sha = self.commit('docs plus common code')
        with patch('checks.pair.run_suite', side_effect=self.record_selection) as run:
            self.assertEqual(pair_main(self.base, self.head, SOV_REPO, self.base_sha, mixed_sha, ''), 0)
        self.assertEqual([call.args[3] for call in run.call_args_list], [[self.common], [self.common]])

        bad_root = self.scratch / 'bad-config'
        bad_toml = bad_root / 'repos/example-org__program.toml'
        bad_toml.parent.mkdir(parents=True)
        bad_toml.write_text(
            '[test]\ncommand = ["runner", "{junit}"]\nno_test_paths = ["../escape.md"]\n'
            '[protected]\npaths = []\n[runner]\nlabel = "gateway"\n'
            '[approvals]\ndir = "approvals/example-org__program"\n',
            encoding='utf-8',
        )
        with patch('checks.targets.CHECKS_ROOT', bad_root):
            with self.assertRaisesRegex(TargetConfigError, r'test\.no_test_paths'):
                load_target('example-org/program')

    def test_empty_computed_selection_with_non_empty_code_diff_selects_all(self):
        untested = self.head / 'packages/sov-untested/app.py'
        untested.parent.mkdir(parents=True, exist_ok=True)
        untested.write_text('VALUE = 1\n', encoding='utf-8')
        sha = self.commit('code change in package without tests')
        all_tests = [self.agent, self.common]
        with patch('checks.pair.run_suite', side_effect=self.record_selection) as run, \
                redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(pair_main(self.base, self.head, SOV_REPO, self.base_sha, sha, ''), 0)
        self.assertEqual([call.args[3] for call in run.call_args_list], [all_tests, all_tests])
        self.assertIn('selecting all packages', errors.getvalue())

    def test_tracked_uppercase_dist_info_and_egg_info_fail_closed(self):
        config = load_target(SOV_REPO)
        for relative in ('demo-1.0.DIST-INFO/METADATA', 'packages/sov-agent/Demo-1.0.EGG-INFO/PKG-INFO'):
            with self.subTest(path=relative):
                self.assertTrue(config.is_protected(relative))
                target = self.head / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('Name: demo\n', encoding='utf-8')
                git_in(self.head, 'add', '-f', '--', relative)
                sha = self.commit(f'track {relative}')
                with self.assertRaisesRegex(ValueError, 'checkout contains tracked package metadata') as direct_error:
                    reject_package_metadata(self.head)
                self.assertIn(relative, str(direct_error.exception))
                with patch('checks.pair.run_suite') as run:
                    with self.assertRaisesRegex(ValueError, 'head: checkout contains tracked package metadata') as pair_error:
                        pair_main(self.base, self.head, SOV_REPO, self.base_sha, sha, '')
                self.assertIn(relative, str(pair_error.exception))
                run.assert_not_called()
                git_in(self.head, 'rm', '-q', '--', relative)
                self.set_base(f'clean {relative}')


class Round5Hardening(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def uv_fixture(self):
        root = self.scratch / 'uv-head'
        bin_path = self.scratch / 'uv'
        bin_path.touch()
        bin_path.chmod(0o700)
        cache = self.scratch / 'uv-cache'
        cache.mkdir(exist_ok=True)
        path = 'packages/sov-agent/tests/test_sample.py'
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).touch()
        (root / 'pyproject.toml').touch()
        (root / 'uv.lock').touch()
        config = replace(load_target(SOV_REPO), uv=UvSettings(bin_path, cache, Path(sys.executable)))
        return root, path, cache, config

    def test_secret_named_env_vars_scrub_short_values_case_insensitively(self):
        keywords = (
            'token', 'secret', 'key', 'pass', 'password', 'bearer', 'auth',
            'dsn', 'credential', 'cookie', 'session', 'private', 'signature',
        )
        env = {
            'SOV_TEST_TOKEN': '12345',
            'PLAIN_SHORT': '54321',
            'EMPTY_TOKEN': '',
            **{f'custom_{word}_var': f'v{idx}' for idx, word in enumerate(keywords)},
        }
        with patch.dict(os.environ, env, clear=True):
            redactions = env_redactions()
        self.assertEqual(redactions['12345'], 'SOV_TEST_TOKEN')
        self.assertNotIn('54321', redactions)
        self.assertNotIn('', redactions)
        for idx, word in enumerate(keywords):
            with self.subTest(keyword=word):
                self.assertEqual(redactions[f'v{idx}'], f'custom_{word}_var')

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_short_secret_value_is_scrubbed_on_failure_and_timeout(self):
        root, path, _cache, config = self.uv_fixture()
        output = (
            b'SOV_TEST_TOKEN=ab12c\n'
            b'  export custom_api_key=z\n'
            b'failed using ab12c and z while non-secret 54321 stays\n'
        )
        env_patch = {
            'SOV_TEST_TOKEN': 'ab12c',
            'custom_api_key': 'z',
            'EMPTY_SECRET': '',
            'PLAIN_SHORT': '54321',
        }
        expected_line = 'failed using <env:SOV_TEST_TOKEN> and <env:custom_api_key> while non-secret 54321 stays'
        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, env_patch, clear=True), \
                patch('checks.pair.subprocess.Popen') as popen:
            def fail(*, timeout):
                os.write(popen.call_args.kwargs['stdout'].fileno(), output)
                return 1

            popen.return_value.__enter__.return_value.wait.side_effect = fail
            with self.assertRaises(RuntimeError) as error:
                run_suite(root, self.scratch / 'short-secret-fail.xml', config.command, [path], repo=SOV_REPO)
        fail_message = str(error.exception)
        self.assertIn(expected_line, fail_message)
        for leaked in ('ab12c', 'SOV_TEST_TOKEN=', 'custom_api_key=', '<env:EMPTY_SECRET>'):
            self.assertNotIn(leaked, fail_message)

        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, env_patch, clear=True), \
                patch('checks.pair.monotonic', side_effect=[10, 11, 910]), \
                patch('checks.pair.subprocess.Popen') as popen, \
                patch('checks.pair.os.killpg'):
            process = popen.return_value.__enter__.return_value
            process.pid = 789

            def timeout_uv(*, timeout):
                os.write(popen.call_args.kwargs['stdout'].fileno(), output)
                raise subprocess.TimeoutExpired(['uv'], timeout)

            process.wait.side_effect = timeout_uv
            with self.assertRaises(PackageTimeout) as uv_timeout:
                run_suite(root, self.scratch / 'short-secret-uv-timeout.xml', config.command, [path], repo=SOV_REPO)
        uv_message = str(uv_timeout.exception)
        self.assertIn(expected_line, uv_message)
        for leaked in ('ab12c', 'SOV_TEST_TOKEN=', 'custom_api_key=', '<env:EMPTY_SECRET>'):
            self.assertNotIn(leaked, uv_message)

        with legacy_sov_target(), \
                patch.dict(os.environ, env_patch, clear=True), \
                patch('checks.pair.monotonic', side_effect=[10, 11, 910]), \
                patch('checks.pair.subprocess.run') as run:
            def timeout_run(*args, **kwargs):
                os.write(kwargs['stdout'].fileno(), output)
                raise subprocess.TimeoutExpired(['pytest'], kwargs['timeout'])

            run.side_effect = timeout_run
            with self.assertRaises(PackageTimeout) as legacy_timeout:
                run_suite(root, self.scratch / 'short-secret-legacy-timeout.xml', config.command, [path], repo=SOV_REPO)
        legacy_message = str(legacy_timeout.exception)
        self.assertIn(expected_line, legacy_message)
        for leaked in ('ab12c', 'SOV_TEST_TOKEN=', 'custom_api_key=', '<env:EMPTY_SECRET>'):
            self.assertNotIn(leaked, legacy_message)

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_bounded_capture_caps_ten_mib_output_during_failure_and_success(self):
        root = self.scratch / 'noisy-head'
        path = 'packages/sov-agent/tests/test_sample.py'
        (root / path).parent.mkdir(parents=True)
        (root / path).touch()

        common_prefix = (
            'import json, os, pathlib, sys\n'
            'sys.stdout.write("early-output-marker\\n")\n'
            'chunk = ("a" * 1023 + "\\n") * 1024\n'
            'for _ in range(10):\n'
            '    sys.stdout.write(chunk)\n'
            'sys.stdout.flush()\n'
            'home = pathlib.Path(os.environ["HOME"])\n'
            'disk_bytes = sum(p.stat().st_size for p in home.rglob("*") if p.is_file())\n'
            'assert disk_bytes <= int(sys.argv[2]), disk_bytes\n'
            'sys.stdout.write(f"final-stdout-disk={disk_bytes}\\n")\n'
            'sys.stdout.flush()\n'
            'sys.stderr.write("final-stderr-marker\\n")\n'
            'sys.stderr.flush()\n'
        )
        fail_command = [
            sys.executable, '-I', '-B', '-c',
            common_prefix + 'raise SystemExit(1)\n',
            '{junit}', str(OUTPUT_CAPTURE_BYTES),
        ]
        pass_command = [
            sys.executable, '-I', '-B', '-c',
            common_prefix
            + 'fd_str, nonce = sys.argv[1].split(":", 1)\n'
            + 'record = {"nonce": nonce, "cases": [{"file": '
            + json.dumps(path)
            + ', "classname": "sample", "name": "test_sample", "outcomes": []}]}\n'
            + 'os.write(int(fd_str), json.dumps(record).encode())\n',
            '{junit}', str(OUTPUT_CAPTURE_BYTES),
        ]

        captures = []
        real_capture = BoundedOutputCapture

        def tracked_capture(*args, **kwargs):
            capture = real_capture(*args, **kwargs)
            captures.append(capture)
            return capture

        minimal_env = {'PATH': os.environ.get('PATH', '')}
        with legacy_sov_target(), \
                patch.dict(os.environ, minimal_env, clear=True), \
                patch('checks.pair.BoundedOutputCapture', side_effect=tracked_capture):
            with self.assertRaisesRegex(RuntimeError, r'no usable result stream \(exit 1\)') as error:
                run_suite(root, self.scratch / 'noisy-fail.xml', fail_command, [path], repo=SOV_REPO)
        self.assertEqual(len(captures), 1)
        self.assertEqual(captures[0].peak_buffered, OUTPUT_CAPTURE_BYTES)
        self.assertEqual(captures[0].retained_bytes, 0)
        self.assertGreater(captures[0].total_bytes, 10 * 1024 * 1024)
        self.assertFalse(Path(captures[0].name).exists())
        tail = str(error.exception).split('\n', 1)[1]
        self.assertEqual(
            tail,
            f'output tail suppressed: capture truncated ({captures[0].total_bytes} bytes seen)',
        )
        self.assertNotIn('final-stdout-disk=0', tail)
        self.assertNotIn('final-stderr-marker', tail)
        self.assertNotIn('early-output-marker', tail)
        self.assertLessEqual(len(tail.encode('utf-8')), OUTPUT_TAIL_BYTES)
        self.assertLessEqual(len(tail.splitlines()), OUTPUT_TAIL_LINES)

        xml = self.scratch / 'noisy-pass.xml'
        with legacy_sov_target(), \
                patch.dict(os.environ, minimal_env, clear=True), \
                patch('checks.pair.BoundedOutputCapture', side_effect=tracked_capture):
            self.assertEqual(run_suite(root, xml, pass_command, [path], repo=SOV_REPO), set())
        self.assertEqual(len(captures), 2)
        self.assertEqual(captures[1].peak_buffered, OUTPUT_CAPTURE_BYTES)
        self.assertEqual(captures[1].retained_bytes, 0)
        self.assertFalse(Path(captures[1].name).exists())
        self.assertEqual(test_counts(xml), Counter({path: 1}))

    def test_bounded_capture_finish_does_not_hang_with_open_write_dup(self):
        capture = BoundedOutputCapture(self.scratch / 'orphan.log')
        orphan_fd = os.dup(capture.fileno())
        try:
            os.write(orphan_fd, b'still alive\n')
            capture.finish(timeout=0.05)
            data, truncated = capture.tail_bytes()
            self.assertFalse(truncated)
            self.assertIn(b'still alive', data)
            self.assertFalse(capture._thread.is_alive())
        finally:
            os.close(orphan_fd)
            capture.close()
        self.assertEqual(capture.retained_bytes, 0)


class Round6Hardening(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def uv_fixture(self):
        root = self.scratch / 'uv-head'
        bin_path = self.scratch / 'uv'
        bin_path.touch()
        bin_path.chmod(0o700)
        cache = self.scratch / 'uv-cache'
        cache.mkdir(exist_ok=True)
        path = 'packages/sov-agent/tests/test_sample.py'
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).touch()
        (root / 'pyproject.toml').touch()
        (root / 'uv.lock').touch()
        config = replace(load_target(SOV_REPO), uv=UvSettings(bin_path, cache, Path(sys.executable)))
        return root, path, cache, config

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_short_secret_scrubs_whole_token_only_and_long_secret_scrubs_substrings(self):
        root, path, _cache, config = self.uv_fixture()
        output = (
            b'short token 12345 remains visible\n'
            b'token chars v1 1a 11 1.0 0.1 a/1 1/a a-1 1-a a_1 1_a a+1 1+a k=1 1=k stay\n'
            b'standalone 1 and (1) and "1" and [1] are scrubbed\n'
            b'1 at start and at end 1\n'
            b'long secret sec123 and presec123post plus xplain6y and env and 9\n'
        )
        flag_name = '_'.join(('CLAUDE', 'CODE', 'CHILD', 'SESSION'))
        long_name = '_'.join(('SOV', 'LONG', 'SECRET'))
        word_name = '_'.join(('API', 'KEY'))
        short_word = ''.join(('e', 'n', 'v'))
        long_word = ''.join(('sec', '123'))
        flag_value = str(1)
        env_patch = {
            'PATH': '/usr/bin:/bin',
            flag_name: flag_value,
            long_name: long_word,
            'PLAIN_LONG': 'plain6',
            'PLAIN_SHORT': '9',
            word_name: short_word,
        }
        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, env_patch, clear=True), \
                patch('checks.pair.subprocess.Popen') as popen:
            def fail(*, timeout):
                os.write(popen.call_args.kwargs['stdout'].fileno(), output)
                return 1

            popen.return_value.__enter__.return_value.wait.side_effect = fail
            with self.assertRaises(RuntimeError) as error:
                run_suite(root, self.scratch / 'token-redact.xml', config.command, [path], repo=SOV_REPO)
        message = str(error.exception)
        self.assertIn('short token 12345 remains visible', message)
        self.assertIn(
            'token chars v1 1a 11 1.0 0.1 a/1 1/a a-1 1-a a_1 1_a a+1 1+a k=1 1=k stay',
            message,
        )
        self.assertIn(
            'standalone <env:CLAUDE_CODE_CHILD_SESSION> and (<env:CLAUDE_CODE_CHILD_SESSION>) '
            'and "<env:CLAUDE_CODE_CHILD_SESSION>" and [<env:CLAUDE_CODE_CHILD_SESSION>] are scrubbed',
            message,
        )
        self.assertIn(
            '<env:CLAUDE_CODE_CHILD_SESSION> at start and at end <env:CLAUDE_CODE_CHILD_SESSION>',
            message,
        )
        self.assertIn(
            'long secret <env:SOV_LONG_SECRET> and pre<env:SOV_LONG_SECRET>post '
            'plus x<env:PLAIN_LONG>y and <env:API_KEY> and 9',
            message,
        )
        for leaked in ('sec123', 'plain6', '<<env:API_KEY>:'):
            self.assertNotIn(leaked, message)
        self.assertEqual(redact_values('1', {'1': 'CLAUDE_CODE_CHILD_SESSION'}), '<env:CLAUDE_CODE_CHILD_SESSION>')


class Round8Hardening(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def uv_fixture(self):
        root = self.scratch / 'uv-head'
        bin_path = self.scratch / 'uv'
        bin_path.touch()
        bin_path.chmod(0o700)
        cache = self.scratch / 'uv-cache'
        cache.mkdir(exist_ok=True)
        path = 'packages/sov-agent/tests/test_sample.py'
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).touch()
        (root / 'pyproject.toml').touch()
        (root / 'uv.lock').touch()
        config = replace(load_target(SOV_REPO), uv=UvSettings(bin_path, cache, Path(sys.executable)))
        return root, path, cache, config

    @staticmethod
    def write_all(fd, data):
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            offset += os.write(fd, view[offset:])

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_unicode_line_separator_secret_is_scrubbed_whole_before_normalisation(self):
        root, path, _cache, config = self.uv_fixture()
        tok_name = '_'.join(('TEST', 'TOKEN'))
        tok_val = 'x' + chr(0x2028) + 'y'
        para_name = '_'.join(('TEST', 'SECRET'))
        para_val = 'p' + chr(0x2029) + 'q'
        short_name = '_'.join(('SHORT', 'KEY'))
        short_val = ''.join(('a', 'b', 'c'))
        output = (
            f'failed using ({tok_val}) and [{para_val}]\n'.encode('utf-8')
            + b'bad\xff' + short_val.encode('utf-8') + b'\xffend\n'
            + b'normal diagnostic line\n'
        )
        env_patch = {
            'PATH': '/usr/bin:/bin',
            tok_name: tok_val,
            para_name: para_val,
            short_name: short_val,
        }
        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, env_patch, clear=True), \
                patch('checks.pair.subprocess.Popen') as popen:
            def fail(*, timeout):
                self.write_all(popen.call_args.kwargs['stdout'].fileno(), output)
                return 1

            popen.return_value.__enter__.return_value.wait.side_effect = fail
            with self.assertRaises(RuntimeError) as error:
                run_suite(root, self.scratch / 'unicode-sep.xml', config.command, [path], repo=SOV_REPO)
        message = str(error.exception)
        lines = message.splitlines()
        self.assertIn(f'failed using (<env:{tok_name}>) and [<env:{para_name}>]', lines)
        self.assertIn(f'bad\ufffd<env:{short_name}>\ufffdend', lines)
        self.assertIn('normal diagnostic line', lines)
        for leaked in (tok_val, para_val, chr(0x2028), chr(0x2029), short_val):
            self.assertNotIn(leaked, message)

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_capture_exceeding_window_suppresses_tail_on_failure_and_timeout(self):
        root, path, _cache, config = self.uv_fixture()
        fail_output = b'z' * (OUTPUT_CAPTURE_BYTES + 2048) + b'sensitive-tail-marker'
        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, {'PATH': '/usr/bin:/bin'}, clear=True), \
                patch('checks.pair.subprocess.Popen') as popen:
            def fail(*, timeout):
                self.write_all(popen.call_args.kwargs['stdout'].fileno(), fail_output)
                return 1

            popen.return_value.__enter__.return_value.wait.side_effect = fail
            with self.assertRaisesRegex(RuntimeError, r'no usable result stream \(exit 1\)') as error:
                run_suite(root, self.scratch / 'truncated-fail.xml', config.command, [path], repo=SOV_REPO)
        tail = str(error.exception).split('\n', 1)[1]
        self.assertEqual(
            tail,
            f'output tail suppressed: capture truncated ({len(fail_output)} bytes seen)',
        )
        self.assertNotIn('sensitive-tail-marker', str(error.exception))
        self.assertNotIn('zzzz', str(error.exception))

        timeout_output = b'q' * (OUTPUT_CAPTURE_BYTES + 128) + b'timeout-tail-marker'
        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, {'PATH': '/usr/bin:/bin'}, clear=True), \
                patch('checks.pair.monotonic', side_effect=[10, 11, 910]), \
                patch('checks.pair.subprocess.Popen') as popen, \
                patch('checks.pair.os.killpg'):
            process = popen.return_value.__enter__.return_value
            process.pid = 901

            def timeout_uv(*, timeout):
                self.write_all(popen.call_args.kwargs['stdout'].fileno(), timeout_output)
                raise subprocess.TimeoutExpired(['uv'], timeout)

            process.wait.side_effect = timeout_uv
            with self.assertRaises(PackageTimeout) as timeout_error:
                run_suite(root, self.scratch / 'truncated-timeout.xml', config.command, [path], repo=SOV_REPO)
        timeout_message = str(timeout_error.exception)
        self.assertIn(
            f'output tail suppressed: capture truncated ({len(timeout_output)} bytes seen)',
            timeout_message,
        )
        self.assertNotIn('timeout-tail-marker', timeout_message)
        self.assertNotIn('qqqq', timeout_message)

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_secret_longer_than_window_suppresses_tail_even_without_truncation(self):
        root, path, _cache, config = self.uv_fixture()
        oversized_name = '_'.join(('SOV', 'LARGE', 'SECRET'))
        oversized_val = 's' * (OUTPUT_CAPTURE_BYTES + 1)
        env_patch = {'PATH': '/usr/bin:/bin', oversized_name: oversized_val}

        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, env_patch, clear=True), \
                patch('checks.pair.subprocess.Popen') as popen:
            def fail_short(*, timeout):
                self.write_all(popen.call_args.kwargs['stdout'].fileno(), b'partial suffix ssssssss\n')
                return 1

            popen.return_value.__enter__.return_value.wait.side_effect = fail_short
            with self.assertRaisesRegex(RuntimeError, r'no usable result stream \(exit 1\)') as error:
                run_suite(root, self.scratch / 'oversized-short.xml', config.command, [path], repo=SOV_REPO)
        tail = str(error.exception).split('\n', 1)[1]
        self.assertEqual(tail, 'output tail suppressed: secret longer than window')
        self.assertNotIn('partial suffix', str(error.exception))
        self.assertNotIn('ssss', str(error.exception))

        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, env_patch, clear=True), \
                patch('checks.pair.subprocess.Popen') as popen:
            def fail_full(*, timeout):
                self.write_all(popen.call_args.kwargs['stdout'].fileno(), oversized_val.encode('utf-8'))
                return 1

            popen.return_value.__enter__.return_value.wait.side_effect = fail_full
            with self.assertRaisesRegex(RuntimeError, r'no usable result stream \(exit 1\)') as full_error:
                run_suite(root, self.scratch / 'oversized-full.xml', config.command, [path], repo=SOV_REPO)
        full_tail = str(full_error.exception).split('\n', 1)[1]
        self.assertEqual(
            full_tail,
            f'output tail suppressed: capture truncated ({len(oversized_val)} bytes seen)',
        )
        self.assertNotIn('ssss', str(full_error.exception))

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_normal_short_failure_still_shows_scrubbed_tail(self):
        root, path, _cache, config = self.uv_fixture()
        short_name = '_'.join(('SHORT', 'KEY'))
        short_val = ''.join(('k', '9', 'x'))
        long_name = '_'.join(('LONG', 'AUTH'))
        long_val = ''.join(('opaque', '-', 'val', '-', '99'))
        output = (
            f'step failed near ({short_val}) and {long_val}\n'
            'assertion failed in test_sample\n'
        ).encode('utf-8')
        env_patch = {'PATH': '/usr/bin:/bin', short_name: short_val, long_name: long_val}
        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, env_patch, clear=True), \
                patch('checks.pair.subprocess.Popen') as popen:
            def fail(*, timeout):
                self.write_all(popen.call_args.kwargs['stdout'].fileno(), output)
                return 1

            popen.return_value.__enter__.return_value.wait.side_effect = fail
            with self.assertRaisesRegex(RuntimeError, r'no usable result stream \(exit 1\)') as error:
                run_suite(root, self.scratch / 'normal-short.xml', config.command, [path], repo=SOV_REPO)
        message = str(error.exception)
        self.assertIn(f'step failed near (<env:{short_name}>) and <env:{long_name}>', message)
        self.assertIn('assertion failed in test_sample', message)
        for forbidden in (short_val, long_val, 'output tail suppressed'):
            self.assertNotIn(forbidden, message)


class Round9Hardening(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def uv_fixture(self):
        root = self.scratch / 'uv-head'
        bin_path = self.scratch / 'uv'
        bin_path.touch()
        bin_path.chmod(0o700)
        cache = self.scratch / 'uv-cache'
        cache.mkdir(exist_ok=True)
        path = 'packages/sov-agent/tests/test_sample.py'
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).touch()
        (root / 'pyproject.toml').touch()
        (root / 'uv.lock').touch()
        config = replace(load_target(SOV_REPO), uv=UvSettings(bin_path, cache, Path(sys.executable)))
        return root, path, cache, config

    @staticmethod
    def write_all(fd, data):
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            offset += os.write(fd, view[offset:])

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'requires a Linux gateway runner')
    def test_assignment_line_dropped_before_redacting_shell_word_secret(self):
        root, path, _cache, config = self.uv_fixture()
        tok_name = '_'.join(('TEST', 'TOKEN'))
        tok_val = ''.join(('exp', 'ort'))
        child_val = ''.join(('x', 'y', 'z'))
        sep_name = '_'.join(('SEP', 'SECRET'))
        sep_val = 'u' + chr(0x2028) + 'v'
        output = (
            f'{tok_val} OTHER={child_val}\n'.encode('utf-8')
            + f'  {tok_val} INDENTED={child_val}'.encode('utf-8')
            + chr(0x2028).encode('utf-8')
            + f'failed during {tok_val} with ({sep_val})\n'.encode('utf-8')
            + b'normal diagnostic line\n'
        )
        env_patch = {
            'PATH': '/usr/bin:/bin',
            tok_name: tok_val,
            sep_name: sep_val,
        }
        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, env_patch, clear=True), \
                patch('checks.pair.subprocess.Popen') as popen:
            def fail(*, timeout):
                self.write_all(popen.call_args.kwargs['stdout'].fileno(), output)
                return 1

            popen.return_value.__enter__.return_value.wait.side_effect = fail
            with self.assertRaises(RuntimeError) as error:
                run_suite(root, self.scratch / 'export-secret.xml', config.command, [path], repo=SOV_REPO)
        message = str(error.exception)
        lines = message.splitlines()
        self.assertIn(f'failed during <env:{tok_name}> with (<env:{sep_name}>)', lines)
        self.assertIn('normal diagnostic line', lines)
        for forbidden in (child_val, 'OTHER', 'INDENTED', tok_val, sep_val, chr(0x2028)):
            self.assertNotIn(forbidden, message)

        only_assignment = f'{tok_val} OTHER={child_val}\n'.encode('utf-8')
        with patch('checks.pair.load_target', return_value=config), \
                patch.dict(os.environ, env_patch, clear=True), \
                patch('checks.pair.subprocess.Popen') as popen:
            def fail_only(*, timeout):
                self.write_all(popen.call_args.kwargs['stdout'].fileno(), only_assignment)
                return 1

            popen.return_value.__enter__.return_value.wait.side_effect = fail_only
            with self.assertRaises(RuntimeError) as only_error:
                run_suite(root, self.scratch / 'export-only.xml', config.command, [path], repo=SOV_REPO)
        only_message = str(only_error.exception)
        self.assertEqual(len(only_message.splitlines()), 1)
        for forbidden in (child_val, 'OTHER', tok_val, f'<env:{tok_name}>'):
            self.assertNotIn(forbidden, only_message)

