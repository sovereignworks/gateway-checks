from importlib.util import find_spec
import json
import os
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks import pytest_junit, targets


CHECKS_REPO_ROOT = Path(__file__).resolve().parents[1]
REPO = 'sovereignworks/example'
TARGET_CONFIG = '''
[test]
command = ["python3", "{{junit}}"]
paths = ["packages/*/tests/test_*.py"]
select = "changed-packages"

[test.packages.demo]

[protected]
paths = []

[runner]
label = "gateway"

[approvals]
dir = "approvals/sovereignworks__example"
'''


class WorkerPluginGuardTests(unittest.TestCase):
    @unittest.skipUnless(find_spec('pytest'), 'pytest is required')
    def test_worker_plugin_passes_check_pending(self):
        import pytest
        from _pytest.config import PytestPluginManager
        from checks import pytest_junit_worker

        worker_hooks = [
            name for name in dir(pytest_junit_worker)
            if name.startswith('pytest_')
        ]
        self.assertEqual(worker_hooks, ['pytest_addoption'])

        pm = PytestPluginManager()
        pm.register(pytest_junit_worker)
        pm.check_pending()

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for is_worker in (False, True):
                with self.subTest(worker=is_worker):
                    stream_pm = PytestPluginManager()
                    stream_pm.register(
                        pytest_junit.stream_plugin(pytest, root, set(), [], worker=is_worker),
                    )
                    stream_pm.check_pending()

    def test_xdist_arguments_leaves_registration_to_gateway_bootstrap(self):
        real_find_spec = pytest_junit.find_spec
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary).resolve() / 'checkout'
            checkout.mkdir()

            def fake_find_spec(name):
                if name == 'xdist':
                    return None
                return real_find_spec(name)

            with patch.object(pytest_junit, 'find_spec', side_effect=fake_find_spec), \
                    patch.object(pytest_junit, 'import_module', return_value=SimpleNamespace()):
                args = pytest_junit.xdist_arguments(checkout)

        self.assertEqual(args, ('-n', 'auto', '--dist', 'loadgroup'))

    @unittest.skipUnless(find_spec('pytest'), 'pytest is required')
    def test_worker_plugin_rejects_checkout_and_untrusted_locations(self):
        import pytest

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            checkout = base / 'checkout'
            pkg = checkout / 'packages' / 'demo'
            fake_checkout_worker = pkg / 'checks' / 'pytest_junit_worker.py'
            fake_checkout_worker.parent.mkdir(parents=True)
            fake_checkout_worker.write_text('def pytest_addoption(pluginmanager): pass\n', encoding='utf-8')
            (pkg / 'checks' / '__init__.py').write_text('', encoding='utf-8')

            untrusted_worker = base / 'other' / 'checks' / 'pytest_junit_worker.py'
            untrusted_worker.parent.mkdir(parents=True)
            untrusted_worker.write_text('def pytest_addoption(pluginmanager): pass\n', encoding='utf-8')

            with self.assertRaisesRegex(ValueError, 'resolves inside the target checkout'):
                pytest_junit.runner_plugins(checkout, ['checks.pytest_junit_worker'], [pkg])

            trusted = pytest_junit.runner_plugins(checkout, ['checks.pytest_junit_worker'], [])
            self.assertEqual(len(trusted), 1)
            self.assertEqual(
                Path(trusted[0].__file__).resolve(),
                pytest_junit.TRUSTED_WORKER_PLUGIN,
            )

            name = pytest_junit.WORKER_PLUGIN
            for fake_origin in (fake_checkout_worker, untrusted_worker):
                with self.subTest(origin=fake_origin):
                    fake_module = SimpleNamespace(__file__=str(fake_origin))
                    with patch.dict(sys.modules, {name: fake_module}):
                        with self.assertRaisesRegex(pytest.UsageError, 'requires trusted module'):
                            pytest_junit.preload_worker_plugin(
                                None, name, str(pytest_junit.TRUSTED_WORKER_PLUGIN),
                            )


class ControllerErrorHandlingTests(unittest.TestCase):
    @unittest.skipUnless(find_spec('pytest'), 'pytest is required')
    def test_main_returns_interrupted_on_collection_error_without_stream(self):
        import pytest

        self._assert_error_exit(
            trigger=lambda plugin: plugin.pytest_collectreport(
                SimpleNamespace(failed=True, longreprtext='collection boom'),
            ),
            expected_rc=int(pytest.ExitCode.INTERRUPTED),
        )

    @unittest.skipUnless(find_spec('pytest'), 'pytest is required')
    def test_main_returns_internal_error_without_stream(self):
        import pytest

        self._assert_error_exit(
            trigger=lambda plugin: plugin.pytest_internalerror('internal boom'),
            expected_rc=int(pytest.ExitCode.INTERNAL_ERROR),
        )

    def _assert_error_exit(self, *, trigger, expected_rc):
        import pytest

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            (base / 'repos').mkdir()
            (base / 'repos' / 'sovereignworks__example.toml').write_text(TARGET_CONFIG, encoding='utf-8')
            checkout = base / 'checkout'
            test_rel = 'packages/demo/tests/test_sample.py'
            test_path = checkout / test_rel
            test_path.parent.mkdir(parents=True)
            test_path.write_text('def test_ok():\n    assert True\n', encoding='utf-8')

            def fake_pytest_main(argv, plugins):
                stream = plugins[-1]
                ret = trigger(stream)
                self.assertIsNone(ret)
                return pytest.ExitCode.OK

            original_cwd = os.getcwd()
            with tempfile.TemporaryFile('w+b') as sink_file:
                dup_fd = os.dup(sink_file.fileno())
                env = {
                    'GATEWAY_TARGET_REPO': REPO,
                    'GATEWAY_CHECKOUT_ROOT': str(checkout),
                    'GATEWAY_PYTEST_PACKAGE_DIR': str(checkout / 'packages' / 'demo'),
                    'UV_PROJECT_ENVIRONMENT': str(Path(sys.prefix).resolve()),
                    'GATEWAY_SELECTED_TESTS': json.dumps([test_rel]),
                }
                try:
                    with patch.object(targets, 'CHECKS_ROOT', base), \
                            patch.dict(os.environ, env), \
                            patch.object(pytest_junit, 'xdist_arguments', return_value=()), \
                            patch.object(pytest, 'main', side_effect=fake_pytest_main):
                        rc = pytest_junit.main(f'{dup_fd}:nonce-1')
                finally:
                    os.chdir(original_cwd)
                    try:
                        os.close(dup_fd)
                    except OSError:
                        pass
                sink_file.seek(0)
                self.assertEqual(sink_file.read(), b'')
            self.assertEqual(rc, expected_rc)


@unittest.skipUnless(
    find_spec('pytest') and find_spec('xdist'),
    'pytest and pytest-xdist are required',
)
class RealXdistTests(unittest.TestCase):
    def run_pytest_junit_xdist(self, files, *, extra_env=None, target_config=TARGET_CONFIG):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            fake_checks = base / 'fake_checks'
            (fake_checks / 'repos').mkdir(parents=True)
            (fake_checks / 'repos' / 'sovereignworks__example.toml').write_text(
                target_config, encoding='utf-8',
            )

            # Give each interpreter the fixture config without importing checks at startup.
            (fake_checks / 'checks').mkdir()
            for name in ('__init__.py', 'pytest_junit.py', 'pytest_junit_worker.py', 'targets.py'):
                copyfile(CHECKS_REPO_ROOT / 'checks' / name, fake_checks / 'checks' / name)

            checkout = base / 'checkout'
            selected = []
            for rel, content in files.items():
                path = checkout / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding='utf-8')
                selected.append(rel)

            nonce = 'xdist-test-nonce'
            runner = (
                'import sys\n'
                'from checks import pytest_junit\n'
                'orig = pytest_junit.xdist_arguments\n'
                'def two_workers(root):\n'
                '    return tuple("2" if arg == "auto" else arg for arg in orig(root))\n'
                'pytest_junit.xdist_arguments = two_workers\n'
                'raise SystemExit(pytest_junit.main(sys.argv[1]))\n'
            )

            pythonpath = [str(fake_checks)]
            if os.environ.get('PYTHONPATH'):
                pythonpath.append(os.environ['PYTHONPATH'])

            env = {
                **os.environ,
                'PYTHONPATH': os.pathsep.join(pythonpath),
                'GATEWAY_TARGET_REPO': REPO,
                'GATEWAY_CHECKOUT_ROOT': str(checkout),
                'GATEWAY_PYTEST_PACKAGE_DIR': str(checkout / 'packages' / 'demo'),
                'UV_PROJECT_ENVIRONMENT': str(Path(sys.prefix).resolve()),
                'GATEWAY_SELECTED_TESTS': json.dumps(selected),
            }
            if extra_env:
                env.update(extra_env)

            with tempfile.TemporaryFile('w+b') as sink_file:
                fd = sink_file.fileno()
                proc = subprocess.run(
                    [sys.executable, '-c', runner, f'{fd}:{nonce}'],
                    cwd=str(checkout / 'packages' / 'demo'),
                    env=env,
                    pass_fds=(fd,),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                sink_file.seek(0)
                stream_raw = sink_file.read().decode('utf-8')
            return proc, stream_raw, nonce

    def test_xdist_pass_fail_and_loadgroup(self):
        with tempfile.TemporaryDirectory() as log_dir:
            group_log = Path(log_dir) / 'group_workers.log'
            proc, stream_raw, nonce = self.run_pytest_junit_xdist(
                {
                    'packages/demo/tests/test_sample.py': (
                        'import os\n'
                        'import pytest\n\n'
                        'def test_pass():\n'
                        '    assert os.environ.get("PYTEST_XDIST_WORKER", "").startswith("gw")\n\n'
                        'def test_fail():\n'
                        '    assert False, "expected xdist failure"\n\n'
                        '@pytest.mark.xdist_group("shared")\n'
                        'def test_group_a():\n'
                        '    worker = os.environ["PYTEST_XDIST_WORKER"]\n'
                        '    with open(os.environ["GATEWAY_TEST_GROUP_LOG"], "a", encoding="utf-8") as f:\n'
                        '        f.write(f"a:{worker}\\n")\n\n'
                        '@pytest.mark.xdist_group("shared")\n'
                        'def test_group_b():\n'
                        '    worker = os.environ["PYTEST_XDIST_WORKER"]\n'
                        '    with open(os.environ["GATEWAY_TEST_GROUP_LOG"], "a", encoding="utf-8") as f:\n'
                        '        f.write(f"b:{worker}\\n")\n'
                    ),
                },
                extra_env={'GATEWAY_TEST_GROUP_LOG': str(group_log)},
            )
            output = proc.stdout + proc.stderr
            self.assertNotIn('PluginValidationError', output)
            self.assertNotIn('INTERNALERROR', output)
            self.assertEqual(proc.returncode, 1, msg=output)

            payload = json.loads(stream_raw)
            self.assertEqual(payload['nonce'], nonce)
            cases = {case['name']: case for case in payload['cases']}
            self.assertEqual(
                set(cases),
                {'test_pass', 'test_fail', 'test_group_a', 'test_group_b'},
            )
            self.assertEqual(cases['test_pass']['outcomes'], [])
            self.assertEqual(cases['test_group_a']['outcomes'], [])
            self.assertEqual(cases['test_group_b']['outcomes'], [])
            self.assertEqual(len(cases['test_fail']['outcomes']), 1)
            self.assertEqual(cases['test_fail']['outcomes'][0][0], 'failure')
            self.assertIn('expected xdist failure', cases['test_fail']['outcomes'][0][1])

            entries = dict(
                line.split(':', 1)
                for line in group_log.read_text(encoding='utf-8').splitlines()
            )
            self.assertEqual(set(entries), {'a', 'b'})
            self.assertTrue(entries['a'].startswith('gw'))
            self.assertEqual(entries['a'], entries['b'])

    def test_xdist_worker_crash_keeps_other_cases(self):
        test_rel = 'packages/demo/tests/test_sample.py'
        for phase, crash in (
            ('call', 'os._exit(1)'),
            ('teardown', 'request.addfinalizer(lambda: os._exit(1))'),
        ):
            with self.subTest(phase=phase):
                proc, stream_raw, nonce = self.run_pytest_junit_xdist({
                    test_rel: (
                        'import os\n'
                        'import pytest\n\n'
                        '@pytest.mark.xdist_group("crash@group")\n'
                        '@pytest.mark.parametrize("value", [1], ids=["case@one"])\n'
                        'def test_crash(request, value):\n'
                        '    if os.environ["PYTEST_XDIST_WORKER"] in {"gw0", "gw1"}:\n'
                        f'        {crash}\n\n'
                        '@pytest.mark.xdist_group("crash@group")\n'
                        'def test_pass_two():\n'
                        '    pass\n\n'
                        '@pytest.mark.xdist_group("survivors")\n'
                        'def test_pass_one():\n'
                        '    pass\n\n'
                        '@pytest.mark.xdist_group("survivors")\n'
                        'def test_fail():\n'
                        '    assert False, "ordinary failure"\n'
                    ),
                })
                output = proc.stdout + proc.stderr
                self.assertNotIn('INTERNALERROR', output)
                self.assertEqual(proc.returncode, 1, msg=output)
                self.assertTrue(stream_raw, msg=output)
                payload = json.loads(stream_raw)
                self.assertEqual(payload['nonce'], nonce)
                self.assertEqual(len(payload['cases']), 4)
                cases = {case['name']: case for case in payload['cases']}
                crash_name = 'test_crash[case@one]'
                self.assertEqual(set(cases), {'test_pass_one', 'test_pass_two', 'test_fail', crash_name})
                self.assertTrue(all(case['file'] == test_rel for case in cases.values()))
                for name in ('test_pass_one', 'test_pass_two'):
                    self.assertEqual(cases[name]['outcomes'], [])
                (kind, detail), = cases['test_fail']['outcomes']
                self.assertEqual(kind, 'failure')
                self.assertIn('ordinary failure', detail)
                (kind, detail), = cases[crash_name]['outcomes']
                self.assertEqual(kind, 'failure')
                self.assertIn(
                    f"crashed while running 'tests/test_sample.py::{crash_name}@crash@group'",
                    detail,
                )

    def test_xdist_rejects_unidentified_worker_report(self):
        import pytest

        test_rel = 'packages/demo/tests/test_sample.py'
        proc, stream_raw, _ = self.run_pytest_junit_xdist(
            {
                'packages/demo/conftest.py': (
                    'import os\n'
                    'import pytest\n\n'
                    '@pytest.hookimpl(hookwrapper=True)\n'
                    'def pytest_report_to_serializable(report):\n'
                    '    data = (yield).get_result()\n'
                    '    if report.when == "call":\n'
                    '        worker = os.environ["PYTEST_XDIST_WORKER"]\n'
                    '        del data["gateway_case"]\n'
                    '        data["when"] = "???"\n'
                    '        data["outcome"] = "failed"\n'
                    '        data["longrepr"] = (\n'
                    '            f"worker {worker!r} crashed while running {report.nodeid!r}"\n'
                    '        )\n'
                ),
                test_rel: 'def test_ok():\n    pass\n',
            },
            extra_env={'GATEWAY_SELECTED_TESTS': json.dumps([test_rel])},
        )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, int(pytest.ExitCode.USAGE_ERROR), msg=output)
        self.assertEqual(stream_raw, '')
        self.assertIn('xdist report has no collected test identity', output)

    def test_xdist_uses_trusted_worker_with_checks_on_ini_pythonpath(self):
        test_rel = 'packages/demo/tests/test_sample.py'
        config = TARGET_CONFIG.replace(
            '[test.packages.demo]\n', '[test.packages.demo]\npythonpath = ["src"]\n',
        )
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'shadow_imported'
            proc, stream_raw, nonce = self.run_pytest_junit_xdist(
                {
                    # Introduce the shadow after controller validation and before worker startup.
                    'conftest.py': (
                        'import os\n'
                        'from pathlib import Path\n'
                        'if "PYTEST_XDIST_WORKER" not in os.environ:\n'
                        '    package = Path(__file__).parent / "packages" / "demo"\n'
                        '    (package / "src").mkdir()\n'
                        '    (package / "checks_fixture").rename(package / "src" / "checks")\n'
                    ),
                    'packages/demo/checks_fixture/__init__.py': '',
                    'packages/demo/checks_fixture/pytest_junit_worker.py': (
                        'import os\n'
                        'from pathlib import Path\n'
                        'Path(os.environ["GATEWAY_TEST_SHADOW_MARKER"]).touch()\n'
                    ),
                    test_rel: (
                        'import os\n'
                        'def test_ok():\n'
                        '    assert os.environ["PYTEST_XDIST_WORKER"].startswith("gw")\n'
                    ),
                },
                extra_env={
                    'GATEWAY_SELECTED_TESTS': json.dumps([test_rel]),
                    'GATEWAY_TEST_SHADOW_MARKER': str(marker),
                },
                target_config=config,
            )

            output = proc.stdout + proc.stderr
            self.assertFalse(marker.exists(), msg=output)
            self.assertEqual(proc.returncode, 0, msg=output)
            self.assertEqual(json.loads(stream_raw), {
                'nonce': nonce,
                'cases': [{
                    'file': test_rel,
                    'classname': 'packages.demo.tests.test_sample',
                    'name': 'test_ok',
                    'outcomes': [],
                }],
            })

    def test_xdist_collection_error_returns_interrupted_without_stream(self):
        import pytest

        proc, stream_raw, _ = self.run_pytest_junit_xdist(
            {
                'packages/demo/tests/test_ok.py': (
                    'def test_ok():\n'
                    '    assert True\n'
                ),
                'packages/demo/tests/test_broken.py': (
                    'raise RuntimeError("broken import during collection")\n'
                ),
            },
        )
        output = proc.stdout + proc.stderr
        self.assertNotIn('PluginValidationError', output)
        self.assertEqual(proc.returncode, int(pytest.ExitCode.INTERRUPTED), msg=output)
        self.assertEqual(stream_raw, '')
        self.assertIn('broken import during collection', output)


if __name__ == '__main__':
    unittest.main()
