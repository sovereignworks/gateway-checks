from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from . import pair, pytest_junit, targets
from .test_sov_config import write_synthetic_target


DEMO_REPO = 'sovereignworks/demo'
FAST_GATE = 'tests/test_fast_gate.py'


class DeselectFilesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_file_deselect_matches_only_the_exact_package_path(self):
        package = self.root / 'packages/demo'
        other = self.root / 'packages/other'
        paths = [
            f'packages/demo/{FAST_GATE}',
            'packages/demo/tests/test_fast_gate_extra.py',
            'packages/demo/tests/test_other.py',
        ]
        other_file = f'packages/other/{FAST_GATE}'
        for entry, expected in (
            (FAST_GATE, paths[1:]),
            ('tests/test_missing.py', paths),
        ):
            with self.subTest(deselect=entry):
                settings = targets.pytest_packages(DEMO_REPO, {'demo': {'deselect': [entry]}})
                self.assertEqual(
                    pytest_junit.group_test_files(
                        self.root, [*paths, other_file], package_settings=settings,
                    ),
                    {package: expected, other: [other_file]},
                )

    def test_node_deselect_keeps_the_file_and_passes_the_pytest_option(self):
        package = self.root / 'packages/demo'
        path = f'packages/demo/{FAST_GATE}'
        node = f'{FAST_GATE}::test_example'
        settings = targets.pytest_packages(
            DEMO_REPO, {'demo': {'deselect': [node, 'tests/test_missing.py']}},
        )
        self.assertEqual(
            pytest_junit.group_test_files(self.root, [path], package_settings=settings),
            {package: [path]},
        )
        argv = pytest_junit.pytest_argv(
            package, self.root / 'pytest.ini', (), [FAST_GATE], settings['demo'].deselect,
        )
        self.assertEqual([arg for arg in argv if arg.startswith('--deselect=')], [
            f'--deselect={node}',
        ])
        self.assertEqual(argv[-2:], ['--', FAST_GATE])

    @unittest.skipUnless(find_spec('pytest'), 'pytest is required')
    def test_file_deselect_prevents_pytest_collection_error(self):
        from pytest import ExitCode

        checkout = self.root / 'checkout'
        package = checkout / 'packages/demo'
        good_file = 'tests/test_ok.py'
        (package / 'tests').mkdir(parents=True)
        (package / FAST_GATE).write_text('import does_not_exist\n', encoding='utf-8')
        (package / good_file).write_text('def test_ok():\n    assert True\n', encoding='utf-8')
        selected = [f'packages/demo/{path}' for path in (FAST_GATE, good_file)]

        bootstrap = (
            'import sys\n'
            'from pathlib import Path\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from checks import pytest_junit, targets\n'
            'targets.CHECKS_ROOT = Path(sys.argv[2])\n'
            'raise SystemExit(pytest_junit.main(sys.argv[3]))\n'
        )

        def run_side(deselect_line, xml):
            checks_root, repo = write_synthetic_target(
                self.root, f'[test.packages.demo]\n{deselect_line}\n', repo=DEMO_REPO,
            )
            with patch.object(targets, 'CHECKS_ROOT', checks_root):
                config = replace(targets.load_target(repo), uv=None)
            command = (
                sys.executable, '-I', '-B', '-c', bootstrap,
                str(pair.CHECKS.parent), str(checks_root), '{junit}',
            )
            with patch.object(pair, 'load_target', return_value=config):
                return pair.run_suite(checkout, xml, command, selected, repo=repo)

        failed_xml = self.root / 'failed.xml'
        interrupted = int(ExitCode.INTERRUPTED)
        with self.assertRaisesRegex(
            RuntimeError,
            rf'no usable result stream \(exit {interrupted}\): result stream is empty or oversized',
        ) as failure:
            run_side('', failed_xml)
        self.assertIn('ModuleNotFoundError', str(failure.exception))
        self.assertFalse(failed_xml.exists())

        passed_xml = self.root / 'passed.xml'
        self.assertFalse(run_side(f'deselect = ["{FAST_GATE}"]', passed_xml))
        self.assertEqual(pair.test_counts(passed_xml), {f'packages/demo/{good_file}': 1})


class SovFileDeselectTests(unittest.TestCase):
    def test_sov_config_declares_file_deselects(self):
        packages = targets.load_target('sovereignworks/sov').packages
        self.assertIn(FAST_GATE, packages['sov-build'].deselect)
        self.assertIn(
            'tests/test_qual_docker_live.py::test_qual_live_docker_container_cycle',
            packages['sov-build'].deselect,
        )
        self.assertEqual(set(packages['sov-ops'].deselect), {
            'tests/dumont/test_dumont_batching.py',
            'tests/dumont/test_dumont_behaviour.py',
            'tests/dumont/test_dumont_conditions.py',
            'tests/dumont/test_dumont_determinism.py',
            'tests/dumont/test_dumont_idle_watcher.py',
            'tests/dumont/test_dumont_interface.py',
        })
