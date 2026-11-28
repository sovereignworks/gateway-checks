"""Run selected pytest files and send outcomes to pair's inherited stream."""
import json
import os
from pathlib import Path
import sys

import pytest


def selected_files(root, selection):
    if selection is None:
        raise ValueError('GATEWAY_SELECTED_TESTS is required')
    names = json.loads(selection)
    if not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names):
        raise ValueError('expected a nonempty list of selected pytest files')
    for name in names:
        path = Path(name)
        if (path.is_absolute() or '..' in path.parts or path.as_posix() != name or
                '::' in name or path.suffix != '.py' or
                not (root / path).resolve().is_relative_to(root) or not (root / path).is_file()):
            raise ValueError(f'invalid selected pytest file: {name!r}')
    return sorted(set(names))


class StreamPlugin:
    def __init__(self, root, selected):
        self.root = root
        self.selected = selected
        self.cases = {}

    def pytest_collection_finish(self, session):
        paths = {item.path for item in session.items}
        if any(not path.resolve().is_relative_to(self.root) for path in paths):
            raise pytest.UsageError('pytest collected a file outside the checkout')
        collected = {path.relative_to(self.root).as_posix() for path in paths}
        if collected != self.selected:
            raise pytest.UsageError('pytest collected a different set of files than requested')

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        outcome = yield
        report = outcome.get_result()
        file = item.path.relative_to(self.root).as_posix()
        case = self.cases.setdefault(item.nodeid, {
            'file': file,
            'classname': file.removesuffix('.py').replace('/', '.'),
            'name': item.nodeid.removeprefix(file + '::'),
            'outcomes': [],
        })
        if report.failed:
            kind = 'failure' if report.when == 'call' else 'error'
            case['outcomes'].append([kind, report.longreprtext])
        elif report.skipped:
            case['outcomes'].append(['skipped', report.longreprtext])


def main(sink):
    fd, nonce = sink.split(':', 1)
    root = Path.cwd().resolve()
    paths = selected_files(root, os.environ.get('GATEWAY_SELECTED_TESTS'))

    # Load package sources from this revision and dependencies from the runner.
    source_paths = []
    for package in sorted(root.glob('packages/*')):
        for directory in (package / 'src', package):
            if directory.is_dir() and directory.resolve().is_relative_to(root):
                source_paths.append(str(directory))
    sys.path[:0] = source_paths

    plugin = StreamPlugin(root, set(paths))
    result = pytest.main([
        '-c', os.devnull, '--rootdir', str(root), '--confcutdir', str(root),
        '--import-mode=importlib', '-p', 'no:cacheprovider', '--', *paths,
    ], plugins=[plugin])
    if result in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED):
        with os.fdopen(int(fd), 'w', encoding='utf-8') as stream:
            json.dump({'nonce': nonce, 'cases': list(plugin.cases.values())}, stream)
    return int(result)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('usage: pytest_junit.py FD:NONCE')
    raise SystemExit(main(sys.argv[1]))
