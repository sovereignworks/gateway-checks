from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import pytest_junit


class PackageIsolationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory).resolve()
        self.package = self.root / 'packages' / 'a'
        self.sibling = self.root / 'packages' / 'b'
        (self.package / 'src').mkdir(parents=True)
        (self.sibling / 'src').mkdir(parents=True)
        self.selected = 'packages/a/tests/test_import.py'
        test_file = self.root / self.selected
        test_file.parent.mkdir()
        test_file.write_text(
            'import b_mod\n\n\ndef test_import():\n    assert b_mod.VALUE == 1\n',
            encoding='utf-8',
        )
        (self.sibling / 'b_mod.py').write_text('VALUE = 1\n', encoding='utf-8')
        self.package_env = {
            'GATEWAY_CHECKOUT_ROOT': str(self.root),
            'GATEWAY_PYTEST_PACKAGE_DIR': str(self.package),
            'GATEWAY_SELECTED_TESTS': json.dumps([self.selected]),
            'UV_PROJECT_ENVIRONMENT': sys.prefix,
        }

    def run_gateway_hooks(self, *, package_mode, names=()):
        config = SimpleNamespace(
            packages={} if package_mode else None,
            ini_options={},
            plugins=names,
        )
        env = self.package_env if package_mode else {
            'GATEWAY_SELECTED_TESTS': self.package_env['GATEWAY_SELECTED_TESTS'],
        }
        observed_paths = []
        sibling_spec = None
        exit_codes = SimpleNamespace(OK=0, TESTS_FAILED=1, INTERRUPTED=2)

        def hookimpl(**options):
            return lambda hook: hook

        def run_pytest(argv, plugins):
            nonlocal sibling_spec
            plugin = plugins[-1]
            plugin.pytest_load_initial_conftests()
            early_config = SimpleNamespace(
                getini={'pythonpath': ()}.__getitem__,
                pluginmanager=SimpleNamespace(register=lambda module, name: None),
            )
            plugin.pytest_load_package_setup(early_config)
            observed_paths.extend(sys.path)
            sibling_spec = find_spec('b_mod')
            return exit_codes.INTERRUPTED

        pytest = SimpleNamespace(hookimpl=hookimpl, main=run_pytest, ExitCode=exit_codes)
        cwd = Path.cwd()
        try:
            os.chdir(self.root)
            with (
                patch.dict(os.environ, env, clear=True),
                patch.dict(sys.modules, pytest=pytest),
                patch.object(sys, 'path', []),
                patch.object(pytest_junit, 'load_target', return_value=config),
            ):
                sys.modules.pop('b_mod', None)
                self.assertEqual(pytest_junit.main('0:nonce'), exit_codes.INTERRUPTED)
        finally:
            os.chdir(cwd)
        return observed_paths, sibling_spec

    def test_package_mode_inserts_only_own_source_paths(self):
        paths, spec = self.run_gateway_hooks(package_mode=True)
        self.assertEqual(paths, [str(self.package / 'src'), str(self.package)])
        self.assertIsNone(spec)

    @unittest.skipUnless(find_spec('pytest') is not None, 'pytest is not installed')
    def test_package_mode_reports_sibling_import_as_collection_error(self):
        runner = Path(pytest_junit.__file__).resolve()
        result = subprocess.run(
            [sys.executable, '-B', str(runner), '1:nonce'],
            cwd=self.root,
            env={**os.environ, **self.package_env, 'GATEWAY_TARGET_REPO': 'sovereignworks/sov'},
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertIn('ERROR collecting tests/test_import.py', output)
        self.assertIn("ModuleNotFoundError: No module named 'b_mod'", output)

    def test_package_mode_refuses_plugin_in_sibling_source_dir(self):
        name = 'gateway_sibling_plugin'
        (self.sibling / 'src' / f'{name}.py').write_text(
            'raise AssertionError("plugin was imported")\n', encoding='utf-8',
        )
        with self.assertRaisesRegex(
            ValueError, f"pytest plugin '{name}' resolves inside the target checkout",
        ):
            self.run_gateway_hooks(package_mode=True, names=(name,))

    def test_whole_checkout_mode_inserts_all_package_source_paths(self):
        paths, spec = self.run_gateway_hooks(package_mode=False)
        self.assertEqual(paths, [
            str(self.package / 'src'), str(self.package),
            str(self.sibling / 'src'), str(self.sibling),
        ])
        self.assertIsNotNone(spec)
        self.assertEqual(Path(spec.origin), self.sibling / 'b_mod.py')


if __name__ == '__main__':
    unittest.main()
