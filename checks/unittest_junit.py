"""Run unittest discovery and send outcome records to the inherited result stream."""
import json
import os
from pathlib import Path
import sys
import unittest


def test_file(test):
    identity = test.id()
    module = type(test).__module__
    if module == 'unittest.loader':
        module = identity.removeprefix('unittest.loader._FailedTest.')
    elif module == 'unittest.suite' and ' (' in identity:
        fixture = identity.partition(' (')[2].removesuffix(')')
        module = fixture.rpartition('.')[0] if identity.startswith(('setUpClass', 'tearDownClass')) else fixture
    imported = sys.modules.get(module)
    source = getattr(imported, '__file__', None)
    if source:
        path = Path(source).resolve()
        if path.is_relative_to(Path.cwd()):
            return path.relative_to(Path.cwd()).as_posix()
    return 'tests/' + module.replace('.', '/') + '.py'


class StreamResult(unittest.TextTestResult):
    def __init__(self, *args):
        super().__init__(*args)
        self.cases = {}

    def outcome(self, test, kind=None, detail=''):
        case = self.cases.get(test)
        if case is None:
            case = {'file': test_file(test), 'classname': type(test).__module__,
                    'name': test.id(), 'outcomes': []}
            self.cases[test] = case
        if kind is not None:
            case['outcomes'].append([kind, str(detail)])

    def addSuccess(self, test):
        super().addSuccess(test)
        self.outcome(test)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.outcome(test, 'failure', self.failures[-1][1])

    def addError(self, test, err):
        super().addError(test, err)
        self.outcome(test, 'error', self.errors[-1][1])

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.outcome(getattr(test, 'test_case', test), 'skipped', reason)

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self.outcome(test, 'skipped', 'expected failure')

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self.outcome(test, 'failure', 'unexpected success')

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            kind = 'failure' if issubclass(err[0], test.failureException) else 'error'
            self.outcome(test, kind, subtest.id())


def leaves(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from leaves(test)
        else:
            yield test


class DiscoveryLoader(unittest.TestLoader):
    def discover(self, start_dir, pattern='test*.py', top_level_dir=None):
        selection = os.environ.get('GATEWAY_SELECTED_TESTS')
        if selection is None:
            return super().discover(start_dir, pattern, top_level_dir)
        wanted = set(json.loads(selection))
        tests = []
        for name in sorted(wanted):
            path = Path(name)
            if not path.is_relative_to('tests') or '..' in path.parts or not path.is_file():
                raise ValueError('invalid unittest rerun file')
            suite = unittest.TestLoader().discover(str(path.parent), pattern=path.name)
            tests.extend(test for test in leaves(suite) if test_file(test) == name)
        if {test_file(test) for test in tests} != wanted:
            raise ValueError('unittest rerun did not discover every selected file')
        return self.suiteClass(tests)


def main(sink):
    fd, nonce = sink.split(':', 1)
    sys.path.insert(0, str(Path.cwd()))
    program = unittest.main(module=None, argv=['python3 -m unittest', 'discover', '-s', 'tests'],
                            testLoader=DiscoveryLoader(), exit=False,
                            testRunner=unittest.TextTestRunner(resultclass=StreamResult))
    result = program.result
    with os.fdopen(int(fd), 'w', encoding='utf-8') as stream:
        json.dump({'nonce': nonce, 'cases': list(result.cases.values())}, stream)
    return int(not result.wasSuccessful())


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('usage: unittest_junit.py FD:NONCE')
    raise SystemExit(main(sys.argv[1]))
