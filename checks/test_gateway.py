from collections import Counter
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from .suite_compare import new_reds
from .targets import CHECKS_ROOT, load_target, matches_path
from .test_edits import REPO, approval_matches, is_test_path, pull_for_patch, repo_approval_matches, rollback_approved
from .first_use import _classify_first_use, _new_red_first_use_tests
from .pair import main as pair_main, run_suite, selected_test_files, test_command, test_count_drops, test_counts


SOV_REPO = 'sovereignworks/sov'


class TargetRepos(unittest.TestCase):
    def run_check(self, script, *args, repo=''):
        path = Path(__file__).with_name(script)
        return subprocess.run(
            [sys.executable, '-I', '-B', str(path), *args],
            env={**os.environ, 'GITHUB_REPOSITORY': repo},
            capture_output=True, text=True, timeout=10,
        )

    def test_configured_repos_pass(self):
        for repo in (REPO, SOV_REPO):
            with self.subTest(repo=repo):
                result = self.run_check('targets.py', repo)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_config_file_onboards_a_new_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = root / 'repos' / 'example-org__program.toml'
            config.parent.mkdir()
            config.write_text(
                '[test]\ncommand = ["test-runner", "{junit}"]\n'
                '[protected]\npaths = []\n'
                '[runner]\nlabel = "gateway"\n'
                '[approvals]\ndir = "approvals/example-org__program"\n',
                encoding='utf-8',
            )
            with patch('checks.targets.CHECKS_ROOT', root):
                self.assertEqual(load_target('Example-Org/Program').command, ('test-runner', '{junit}'))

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
        result = self.run_check('targets.py', '../x')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('invalid repository name', result.stderr)

    def test_sov_command_loads_from_its_trusted_toml(self):
        with (CHECKS_ROOT / 'repos/sovereignworks__sov.toml').open('rb') as stream:
            config = tomllib.load(stream)
        self.assertEqual(test_command(SOV_REPO), config['test']['command'])
        self.assertEqual(test_command(SOV_REPO)[-2:], ['{checks}/pytest_junit.py', '{junit}'])

    def test_sandbox_config_preserves_the_v02_command_and_approval_path(self):
        config = load_target(REPO)
        self.assertEqual(list(config.command), [
            'python3', '-I', '-B', '{checks}/unittest_junit.py', '{junit}',
        ])
        self.assertEqual(config.test_paths, ())
        self.assertEqual(config.protected_paths, ())
        self.assertEqual(config.approvals_dir, 'approvals')


class TestEdits(unittest.TestCase):
    def test_paths(self):
        for path in ('tests/nested/data.json', 'test_root.py', 'jobs/test_job.py'):
            with self.subTest(path=path):
                self.assertTrue(is_test_path(path))
        self.assertFalse(is_test_path('jobs/contest_job.py'))

    def test_sov_protected_paths(self):
        patterns = load_target(SOV_REPO).protected_paths
        for path in (
            '.github/workflows/example.yml',
            'packages/sov-ops/hosts/nested/example.toml',
            'packages/sov-agent/sov_agent/redaction.py',
            'migrations/0001.sql',
            'packages/example/db/migrations/nested/0001.sql',
        ):
            with self.subTest(path=path):
                self.assertTrue(any(matches_path(path, pattern) for pattern in patterns))
        self.assertFalse(any(matches_path('packages/example/migrations.py', pattern) for pattern in patterns))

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

    @unittest.skipUnless(hasattr(os, 'memfd_create') and find_spec('pytest') is not None,
                         'requires Linux and pytest')
    def test_sov_command_runs_only_selected_files(self):
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            root = scratch / 'target'
            selected = 'packages/example/tests/test_selected.py'
            unselected = 'packages/example/tests/test_unselected.py'
            (root / selected).parent.mkdir(parents=True)
            (root / selected).write_text('def test_pass(): pass\n', encoding='utf-8')
            (root / unselected).write_text('def test_red(): assert False\n', encoding='utf-8')
            (root / 'pytest.ini').write_text('[pytest]\naddopts = --untrusted-option\n', encoding='utf-8')
            command = test_command(SOV_REPO)
            command[0] = sys.executable
            xml = scratch / 'selected.xml'
            self.assertEqual(run_suite(root, xml, command, [selected]), set())
            self.assertEqual(test_counts(xml), Counter({selected: 1}))
            with self.assertRaisesRegex(RuntimeError, 'no usable result stream'):
                run_suite(root, scratch / 'missing-selection.xml', command)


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
