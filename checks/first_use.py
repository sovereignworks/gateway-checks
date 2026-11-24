# Copied from bt-ops rm/bt_land.py at 3e0614e86e4e972bf5d601614d380139812f6c2f; keep in sync, do not fork logic.
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from checks import test_judge
from checks.pair import run_suite, test_command


def _classify_first_use(snapshot, after):
    """The already-imported parent alone decides rollback from both observations."""
    tests = snapshot["tests"]
    red, known, unverified = [], [], []
    for t in tests:
        prior = snapshot["before"][t]
        previous = test_judge.Judgment(**prior) if prior is not None else None
        current = test_judge.Judgment(**after[t])
        comparison = test_judge.compare(current, previous)
        if comparison.status == "NEW RED":
            red.append(t)
        elif comparison.status == "PRE-EXISTING":
            known.append(t)
        elif comparison.status == "UNVERIFIED":
            unverified.append(comparison.reason)
    detail = f"; pre-existing red: {', '.join(known)}" if known else ""
    if red:
        uncertainty = f"; also UNVERIFIED: {'; '.join(unverified)}" if unverified else ""
        return False, f"red in the deployed folder: {', '.join(red)}{uncertainty}{detail}"
    if unverified:
        return None, f"first_use UNVERIFIED: {'; '.join(unverified)}{detail}"
    return True, (f"{len(tests)} test file(s) checked in the deployed folder{detail}" if tests else "no test file covers the change (deploy only)")


def _new_red_first_use_tests(snapshot, after):
    return [t for t in snapshot["tests"] if test_judge.compare(
        test_judge.Judgment(**after[t]),
        test_judge.Judgment(**snapshot["before"][t]) if snapshot["before"][t] is not None else None,
    ).status == "NEW RED"]


def observe(root, xml, command, selected=None):
    run_suite(root, xml, command, selected)
    files = {}
    for case in ET.parse(xml).getroot().iter('testcase'):
        name = case.get('file', '')
        path = Path(name)
        if (not path.is_relative_to('tests') or '..' in path.parts or path.suffix != '.py' or
                not (root / path).resolve().is_relative_to(root.resolve()) or not (root / path).is_file()):
            raise ValueError(f'unverified unittest source {name!r}')
        status = 'PASS'
        if case.find('failure') is not None or case.find('error') is not None:
            status = 'RED'
        if name not in files or status == 'RED':
            files[name] = test_judge.Judgment(status, name)._asdict()
    if selected is not None and set(files) != set(selected):
        raise ValueError('rerun report differs from the requested test files')
    return files


def main(base, head, repo):
    command = test_command(repo)
    with tempfile.TemporaryDirectory(prefix='gateway-first-use-') as directory:
        scratch = Path(directory)
        baseline = observe(base, scratch / 'before.xml', command)
        after = observe(head, scratch / 'after.xml', command)
        snapshot = {'tests': sorted(after), 'before': {name: baseline.get(name) for name in after}}
        result, detail = _classify_first_use(snapshot, after)
        new_reds = _new_red_first_use_tests(snapshot, after)
        marker, files = 'ok', snapshot['tests']
        if new_reds:
            again = observe(head, scratch / 'again.xml', command, new_reds)
            final = {**after, **again}
            result, detail = _classify_first_use(snapshot, final)
            files = _new_red_first_use_tests(snapshot, final)
            if files:
                marker = 'red'
            else:
                marker, files = 'flake', new_reds
                print('first-use flake')
        if result is None:
            raise RuntimeError(detail)
        print(repr(detail))
        print(f'FIRST-USE RESULT: {marker} {json.dumps(files, ensure_ascii=True)}', flush=True)
        return int(marker == 'red')


if __name__ == '__main__':
    try:
        _, base, head, repo = sys.argv
        raise SystemExit(main(Path(base), Path(head), repo))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, ET.ParseError) as exc:
        print(f'first_use UNVERIFIED: {str(exc)!r}', file=sys.stderr)
        raise SystemExit(2)
