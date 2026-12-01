import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks import pair, pytest_junit, targets


REPO = 'sovereignworks/example'
BASE_SHA = 'a' * 40
CHECKS_SHA = 'b' * 40
TEST_FILE = 'packages/demo/tests/test_example.py'
TARGET = '''
[test]
command = ["python3", "{{junit}}"]
paths = ["packages/*/tests/test_*.py"]
select = "changed-packages"
{timeout}

[test.packages.demo]

[protected]
paths = []

[runner]
label = "gateway"

[approvals]
dir = "approvals/sovereignworks__example"
'''


class PairSpeedTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        self.checkout = self.root / 'checkout'
        test = self.checkout / TEST_FILE
        test.parent.mkdir(parents=True)
        test.touch()
        self.config_path = self.root / 'repos' / 'sovereignworks__example.toml'
        self.config_path.parent.mkdir()
        self.enterContext(patch.object(targets, 'CHECKS_ROOT', self.root))
        self.write_config()
        self.output = self.root / 'results'
        self.result_path = self.output / 'demo.json'
        self.cases = [{
            'file': TEST_FILE, 'classname': 'packages.demo.tests.test_example',
            'name': 'test_example', 'outcomes': [['failure', 'example red']],
        }]
        self.enterContext(redirect_stdout(io.StringIO()))

    def write_config(self, timeout=''):
        self.config_path.write_text(TARGET.format(timeout=timeout), encoding='utf-8')

    def run_command(self, *args, **kwargs):
        cases, _ = pair.case_elements(self.cases, kwargs['root'], kwargs['selected'])
        return cases, 300

    def test_side_timeout_config(self):
        self.assertEqual(targets.load_target(REPO).side_timeout_s, 900)
        for value in (60, 3600, 14400):
            with self.subTest(value=value):
                self.write_config(f'side_timeout_s = {value}')
                self.assertEqual(targets.load_target(REPO).side_timeout_s, value)
        for value in ('59', '14401', 'true', '60.0', '"3600"'):
            with self.subTest(value=value):
                self.write_config(f'side_timeout_s = {value}')
                with self.assertRaisesRegex(targets.TargetConfigError, 'side_timeout_s'):
                    targets.load_target(REPO)

    def test_grouped_timeout_uses_configured_deadline_and_message(self):
        self.write_config('side_timeout_s = 3600')
        with patch.object(pair, 'monotonic', side_effect=[100, 3700]), \
                patch.object(pair, 'run_command', side_effect=subprocess.TimeoutExpired([], 3600)) as run:
            with self.assertRaisesRegex(pair.PackageTimeout, r'\(side cap 3600 s, 3600 s used;'):
                pair.run_suite(self.checkout, self.root / 'timeout.xml', ['pytest'], [TEST_FILE], repo=REPO)
        self.assertEqual(run.call_args.args[4], 3700)
        self.assertEqual(run.call_args.kwargs['side_timeout'], 3600)

    def test_xdist_flags_require_an_importable_module(self):
        for available in (True, False):
            with self.subTest(available=available), \
                    patch.object(pytest_junit, 'find_spec', return_value=None), \
                    patch.object(pytest_junit, 'import_module',
                                 side_effect=None if available else ModuleNotFoundError('xdist')) as load:
                xdist = pytest_junit.xdist_arguments(self.checkout)
                argv = pytest_junit.pytest_argv(
                    self.checkout, self.root / 'pytest.ini', (), [TEST_FILE], xdist=xdist,
                )
                load.assert_called_once_with('xdist')
                if available:
                    self.assertEqual(argv[argv.index('-n'):argv.index('--')],
                                     ['-n', 'auto', '--dist', 'loadgroup'])
                    self.assertEqual(
                        [name for flag, name in zip(argv, argv[1:]) if flag == '-p'],
                        ['no:cacheprovider'],
                    )
                    pytest = SimpleNamespace(hookimpl=lambda **kwargs: lambda method: method)
                    controller = pytest_junit.stream_plugin(pytest, self.checkout, {TEST_FILE}, [])
                    gateway = unittest.mock.Mock()
                    controller.pytest_xdist_newgateway(gateway)
                    worker_file = Path(pytest_junit.__file__).resolve().parent / 'pytest_junit_worker.py'
                    gateway.remote_exec.assert_called_once_with(
                        pytest_junit.preload_worker_plugin,
                        name='checks.pytest_junit_worker',
                        worker_path=str(worker_file),
                    )
                    gateway.remote_exec.return_value.waitclose.assert_called_once_with()
                else:
                    self.assertNotIn('-n', argv)
                    self.assertNotIn('--dist', argv)
                    self.assertNotIn('checks.pytest_junit_worker', argv)
                self.assertEqual(argv[-2:], ['--', TEST_FILE])

    def test_exact_base_result_bypasses_test_command(self):
        self.write_base_result()
        results = pair.BaseResults(REPO, BASE_SHA, CHECKS_SHA, input_dir=self.output)
        with patch.object(pair, 'run_command') as run:
            xml = self.root / 'reused.xml'
            self.assertTrue(pair.run_base_suite(self.checkout, xml, ['pytest'], [TEST_FILE],
                                                REPO, results))
        run.assert_not_called()
        self.assertEqual(pair.test_counts(xml), {TEST_FILE: 1})
        self.assertIn('package demo: reused exact base result', __import__('sys').stdout.getvalue())

    def test_partial_restore_runs_base_only_for_the_missing_package(self):
        other_test = 'packages/other/tests/test_other.py'
        other_path = self.checkout / other_test
        other_path.parent.mkdir(parents=True)
        other_path.touch()
        self.config_path.write_text(
            TARGET.format(timeout='') + '\n[test.packages.other]\n', encoding='utf-8',
        )
        self.write_base_result()
        other_cases, _ = pair.case_elements(
            [{**self.cases[0], 'file': other_test, 'classname': 'packages.other.tests.test_other'}],
            self.checkout, {other_test},
        )
        results = pair.BaseResults(REPO, BASE_SHA, CHECKS_SHA, input_dir=self.output)
        xml = self.root / 'partial.xml'
        with patch.object(pair, 'run_command', return_value=(other_cases, 300)) as run:
            pair.run_base_suite(self.checkout, xml, ['pytest'], [TEST_FILE, other_test],
                                REPO, results)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], other_path.parent.parent)
        self.assertEqual(run.call_args.kwargs['selected'], {other_test})
        self.assertEqual(pair.test_counts(xml), {TEST_FILE: 1, other_test: 1})

    def test_pr_mode_does_not_publish_a_computed_base_result(self):
        head = self.root / 'head'
        head_test = head / TEST_FILE
        head_test.parent.mkdir(parents=True)
        head_test.touch()
        restored = self.root / 'restored'
        restored.mkdir()
        with patch.dict('os.environ', {
            'GATEWAY_BASE_RESULTS_IN': str(restored),
            'GATEWAY_BASE_RESULTS_OUT': str(self.output),
        }), patch.object(pair, 'checkout_commit', side_effect=[BASE_SHA, CHECKS_SHA]), \
                patch.object(pair, 'reject_package_metadata'), \
                patch.object(pair, 'select_pair_tests', return_value=([TEST_FILE], [TEST_FILE])), \
                patch.object(pair, 'run_command', side_effect=self.run_command) as run, \
                patch.object(pair.BaseResults, 'publish', autospec=True,
                             side_effect=pair.BaseResults.publish) as publish:
            status = pair.cli([
                str(self.checkout), str(head), REPO, BASE_SHA, 'c' * 40, '', '--package', 'demo',
            ])
        self.assertEqual(status, 0)
        self.assertEqual([call.kwargs['root'] for call in run.call_args_list], [self.checkout, head])
        publish.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertEqual(list(restored.iterdir()), [])

    def write_base_result(self):
        results = pair.BaseResults(REPO, BASE_SHA, CHECKS_SHA, output_dir=self.output)
        elements, _ = pair.case_elements(self.cases, self.checkout, {TEST_FILE})
        results.remember('demo', elements)
        results.publish()
        return json.loads(self.result_path.read_bytes())

    def test_each_identity_mismatch_runs_base(self):
        original = self.write_base_result()
        for key, value in (
            ('repo', 'sovereignworks/other'), ('base_sha', 'c' * 40),
            ('checks_sha', 'd' * 40), ('package', 'other'), ('schema', 2), ('schema', True),
        ):
            with self.subTest(key=key, value=value):
                self.result_path.write_text(json.dumps({**original, key: value}), encoding='utf-8')
                xml = self.root / f'{key}-{value == True}.xml'
                self.assert_base_runs(xml)

    def test_unreadable_result_runs_base(self):
        self.write_base_result()
        with patch('checks.pair.open', side_effect=PermissionError('unreadable'), create=True):
            self.assert_base_runs(self.root / 'unreadable.xml')

    def test_missing_or_malformed_results_run_base(self):
        self.assert_base_runs(self.root / 'missing.xml')
        self.output.mkdir()
        self.result_path.write_text('{', encoding='utf-8')
        self.assert_base_runs(self.root / 'malformed.xml')

    def assert_base_runs(self, xml):
        results = pair.BaseResults(REPO, BASE_SHA, CHECKS_SHA, input_dir=self.output)
        with patch.object(pair, 'run_command', side_effect=self.run_command) as run:
            pair.run_base_suite(self.checkout, xml, ['pytest'], [TEST_FILE], REPO, results)
        run.assert_called_once()

    def test_base_only_writes_schema_and_records_reds(self):
        with patch.object(pair, 'checkout_commit', side_effect=[BASE_SHA, CHECKS_SHA]), \
                patch.object(pair, 'reject_package_metadata'), \
                patch.object(pair, 'selected_test_files', return_value=[TEST_FILE]), \
                patch.object(pair, 'run_command', side_effect=self.run_command) as run:
            status = pair.cli(['--base-only', str(self.checkout), REPO, BASE_SHA, '--out', str(self.output)])
        self.assertEqual(status, 0)
        run.assert_called_once()
        self.assertEqual(json.loads(self.result_path.read_bytes()), {
            'schema': 1, 'repo': REPO, 'base_sha': BASE_SHA, 'checks_sha': CHECKS_SHA,
            'package': 'demo', 'cases': self.cases, 'counts': {TEST_FILE: 1},
        })

    def test_base_only_returns_one_without_a_result_stream(self):
        with patch.object(pair, 'checkout_commit', side_effect=[BASE_SHA, CHECKS_SHA]), \
                patch.object(pair, 'reject_package_metadata'), \
                patch.object(pair, 'selected_test_files', return_value=[TEST_FILE]), \
                patch.object(pair, 'run_command', side_effect=RuntimeError('no usable result stream')), \
                patch('sys.stderr', new_callable=io.StringIO):
            status = pair.cli(['--base-only', str(self.checkout), REPO, BASE_SHA, '--out', str(self.output)])
        self.assertEqual(status, 1)
        self.assertFalse(self.result_path.exists())

    def test_base_only_stores_the_qualified_repo_for_a_short_name(self):
        with patch.object(pair, 'checkout_commit', side_effect=[BASE_SHA, CHECKS_SHA]), \
                patch.object(pair, 'reject_package_metadata'), \
                patch.object(pair, 'selected_test_files', return_value=[TEST_FILE]), \
                patch.object(pair, 'run_command', side_effect=self.run_command):
            status = pair.cli([
                '--base-only', str(self.checkout), 'example', BASE_SHA, '--out', str(self.output),
            ])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(self.result_path.read_bytes())['repo'], REPO)


class StreamAndWorkflowTests(unittest.TestCase):
    def test_xdist_worker_reports_and_collection_validation(self):
        class UsageError(Exception):
            pass

        pytest = SimpleNamespace(
            UsageError=UsageError, hookimpl=lambda **kwargs: lambda method: method,
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / 'packages' / 'demo'
            worker = pytest_junit.stream_plugin(pytest, root, {TEST_FILE}, [], pytest_root=package, worker=True)
            controller = pytest_junit.stream_plugin(pytest, root, {TEST_FILE}, [], pytest_root=package)
            item = SimpleNamespace(path=root / TEST_FILE, nodeid='tests/test_example.py::test_example[p@1]')
            session = SimpleNamespace(items=[item], config=SimpleNamespace(workeroutput={}))
            worker.pytest_collection_modifyitems(session.items)
            item.nodeid += '@shared'
            worker.pytest_collection_finish(session)

            for when, failed, skipped, detail in (
                ('setup', False, False, ''),
                ('call', True, False, 'example red'),
                ('teardown', False, True, 'example skip'),
            ):
                report = SimpleNamespace(when=when, failed=failed, skipped=skipped, longreprtext=detail)
                hook = worker.pytest_runtest_makereport(item, None)
                next(hook)
                with self.assertRaises(StopIteration):
                    hook.send(SimpleNamespace(get_result=lambda: report))
                worker.pytest_runtest_logreport(report)
                controller.pytest_runtest_logreport(report)

            self.assertEqual(worker.cases, {})
            self.assertEqual(list(controller.cases.values()), [{
                'file': TEST_FILE, 'classname': 'packages.demo.tests.test_example',
                'name': 'test_example[p@1]',
                'outcomes': [['failure', 'example red'], ['skipped', 'example skip']],
            }])
            for path in (package / 'tests' / 'test_unselected.py', root.parent / 'test_outside.py'):
                with self.subTest(path=path):
                    item.path = path
                    with self.assertRaises(UsageError):
                        worker.pytest_collection_finish(session)
                    with self.assertRaises(UsageError):
                        controller.pytest_testnodedown(SimpleNamespace(workeroutput=session.config.workeroutput))

    def test_workflow_cache_operations_use_the_exact_package_key(self):
        workflow = pair.CHECKS.parent / '.github' / 'workflows' / 'sov-required.yml'
        text = workflow.read_text(encoding='utf-8')
        self.assertNotRegex(text, r'(?m)^\s*restore-keys\s*:')
        self.assertNotIn('actions/cache/save', text)
        self.assertNotIn('GATEWAY_BASE_RESULTS_OUT', text)
        steps = re.findall(
            r'(?m)^        uses: actions/cache/(restore|save)@[0-9a-f]{40} # v4\.2\.0\n'
            r'        with:\n((?:          [^\n]+\n)+)',
            text,
        )
        self.assertEqual([operation for operation, _ in steps], ['restore', 'restore'])
        key = 'gateway-base-${{ env.BASE_SHA }}-${{ env.CHECKS_SHA }}-${{ matrix.package }}'
        for operation, inputs in steps:
            with self.subTest(operation=operation):
                self.assertIn(f'          key: {key}\n', inputs)
                self.assertIn('          path: .gateway-base-results/${{ matrix.package }}.json\n', inputs)
        self.assertIn('          lookup-only: true\n', steps[0][1])
        self.assertIn("if: matrix.has_base && steps.lookup_base.outputs.cache-hit == 'true'", text)
        self.assertIn('BASE_CACHE_HIT: ${{ steps.restore_base.outputs.cache-hit }}', text)
        self.assertRegex(
            text,
            r'(?m)^      - name: Compare base and candidate JUnit results\n'
            r'(?:        [^\n]*\n)*?'
            r'        run: \|\n'
            r'          set -eu\n'
            r'(?:          #[^\n]*\n)*'
            r'          unset ACTIONS_RUNTIME_TOKEN ACTIONS_CACHE_URL(?: [^\n]*)?\n'
            r'(?:          [^\n]*\n)*?'
            r'          exec python3 -I "\$SCRATCH/checks/checks/pair\.py" ',
        )


if __name__ == '__main__':
    unittest.main()
