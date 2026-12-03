import configparser
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


class ParallelCITests(unittest.TestCase):
    def test_helpers_are_not_collected(self):
        from checks import pair

        for name in ('test_command', 'test_counts', 'test_count_drops'):
            with self.subTest(helper=name):
                self.assertIs(getattr(getattr(pair, name), '__test__', None), False)

    def test_pytest_configuration(self):
        config = configparser.ConfigParser()
        self.assertEqual(config.read('pytest.ini'), ['pytest.ini'])
        self.assertEqual(config['pytest']['pythonpath'].split(), ['.'])
        self.assertEqual(config['pytest']['testpaths'].split(), ['checks'])
        self.assertEqual(
            shlex.split(config['pytest']['addopts']),
            ['--strict-markers', '-W', 'error', '--durations=20'],
        )

    def test_ci_installs_and_uses_parallel_randomized_plugins(self):
        workflow = Path('.github/workflows/ci.yml').read_text(encoding='utf-8')
        # The supplied workflow uses single-line run steps.
        commands = [
            shlex.split(line.strip()[len('- run:'):].strip())
            for line in workflow.splitlines()
            if line.strip().startswith('- run:')
        ]
        installs = [
            command for command in commands
            if command[:5] == ['python3', '-m', 'pip', 'install', 'pytest==8.3.5']
        ]
        self.assertEqual(len(installs), 1)
        for package in (
            'pytest==8.3.5',
            'pytest-xdist==3.6.1',
            'pytest-randomly==3.16.0',
            'pytest-timeout==2.3.1',
        ):
            with self.subTest(package=package):
                self.assertIn(package, installs[0])
        self.assertIn(
            ['python3', '-W', 'error', '-m', 'pytest', '-n', 'auto',
             '-p', 'randomly', '--timeout=60', '--durations=20', '-v', 'checks'],
            commands,
        )

    def test_reversing_order_exposes_dependency(self):
        fixture = textwrap.dedent('''\
            import unittest

            state = []

            class OrderDependent(unittest.TestCase):
                def test_prepare(self):
                    state.append('ready')

                def test_consume(self):
                    self.assertEqual(state, ['ready'], 'preparation must run first')
        ''')
        prepare = 'order_probe.OrderDependent.test_prepare'
        consume = 'order_probe.OrderDependent.test_consume'
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'order_probe.py').write_text(fixture, encoding='utf-8')
            forward = subprocess.run(
                [sys.executable, '-m', 'unittest', '-v', prepare, consume],
                cwd=directory, capture_output=True, text=True, timeout=30,
            )
            forward_output = forward.stdout + forward.stderr
            self.assertEqual(forward.returncode, 0, forward_output)
            self.assertIn('Ran 2 tests', forward_output)
            reverse = subprocess.run(
                [sys.executable, '-m', 'unittest', '-v', consume, prepare],
                cwd=directory, capture_output=True, text=True, timeout=30,
            )
            reverse_output = reverse.stdout + reverse.stderr
            self.assertEqual(reverse.returncode, 1, reverse_output)
            self.assertIn('Ran 2 tests', reverse_output)
            self.assertIn('FAIL: test_consume', reverse_output)
            self.assertIn('preparation must run first', reverse_output)
            self.assertIn('FAILED (failures=1)', reverse_output)


if __name__ == '__main__':
    unittest.main()
