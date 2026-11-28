from collections import Counter
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from checks.suite_compare import report
from checks.targets import TargetConfigError, load_target, matches_path
from checks.test_edits import in_checkout


CHECKS = Path(__file__).resolve().parent
RESULT_LIMIT = 32 * 1024 * 1024
INVALID_XML = re.compile(r'[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]')


def qualified_repo(repo):
    # Keep the existing first-use caller and Python call sites accepting short names.
    return repo if '/' in repo else f'sovereignworks/{repo}'


def test_command(repo):
    return list(load_target(qualified_repo(repo)).command)


def selected_test_files(root, sha, patterns):
    if not patterns:
        return None
    entries = subprocess.check_output(
        ['git', 'ls-tree', '--full-tree', '-r', '--name-only', '-z', sha],
        cwd=root, timeout=300,
    )
    paths = (os.fsdecode(entry) for entry in entries.split(b'\0') if entry)
    selected = sorted(path for path in paths if any(matches_path(path, pattern) for pattern in patterns))
    if not selected:
        raise ValueError(f'{root.name}: test.paths matched no tracked files')
    return selected


def write_junit(payload, nonce, root, xml, returncode):
    record = json.loads(payload)
    if not isinstance(record, dict) or record.get('nonce') != nonce:
        raise ValueError('invalid result stream nonce')
    cases = record.get('cases')
    if not isinstance(cases, list) or not cases:
        raise ValueError('result stream contains no test cases')
    suite = ET.Element('testsuite', name='unittest', tests=str(len(cases)))
    red = False
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError('invalid testcase record')
        attributes = {key: case.get(key) for key in ('file', 'classname', 'name')}
        if any(not isinstance(value, str) or not value or INVALID_XML.search(value)
               for value in attributes.values()):
            raise ValueError('invalid testcase identity')
        path = Path(attributes['file'])
        if (path.is_absolute() or '..' in path.parts or path.suffix != '.py' or
                path.as_posix() != attributes['file'] or
                not (root / path).resolve().is_relative_to(root)):
            raise ValueError('invalid testcase source')
        outcomes = case.get('outcomes')
        if not isinstance(outcomes, list):
            raise ValueError('invalid testcase outcomes')
        element = ET.SubElement(suite, 'testcase', attributes)
        for outcome in outcomes:
            if (not isinstance(outcome, list) or len(outcome) != 2 or
                    outcome[0] not in ('error', 'failure', 'skipped') or
                    not isinstance(outcome[1], str)):
                raise ValueError('invalid testcase outcome')
            kind, detail = outcome
            red |= kind in ('error', 'failure')
            ET.SubElement(element, kind).text = INVALID_XML.sub('\ufffd', detail)
    if returncode not in (0, 1, 2) or bool(returncode) != red:
        raise RuntimeError('result stream does not account for the test command exit status')
    with xml.open('xb') as output:
        ET.ElementTree(suite).write(output, encoding='utf-8', xml_declaration=True)


def run_suite(root, xml, command, selected=None, *, repo=None):
    root = root.resolve()
    xml = xml.resolve()
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ}
    if selected is not None:
        env['GATEWAY_SELECTED_TESTS'] = json.dumps(selected)
    if repo is not None:
        env['GATEWAY_TARGET_REPO'] = repo
    with tempfile.TemporaryDirectory(prefix='gateway-child-') as child_directory:
        env.update(HOME=child_directory, TMPDIR=child_directory, PYTHONDONTWRITEBYTECODE='1')
        if xml.is_relative_to(root) or xml.is_relative_to(Path(child_directory)):
            raise ValueError('JUnit path must be outside the child directories')
        nonce = secrets.token_hex(32)
        fd = os.memfd_create(f'gateway-results-{nonce}', os.MFD_CLOEXEC)
        try:
            sink = f'{fd}:{nonce}'
            argv = [arg.replace('{checks}', str(CHECKS)).replace('{junit}', sink) for arg in command]
            result = subprocess.run(argv, cwd=root, env=env, pass_fds=(fd,), timeout=900,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if os.fstat(fd).st_size > RESULT_LIMIT:
                raise ValueError('result stream exceeds the size limit')
            payload = os.pread(fd, RESULT_LIMIT + 1, 0)
        finally:
            os.close(fd)
    if not payload or len(payload) > RESULT_LIMIT:
        raise RuntimeError(f'{root.name}: test command produced no usable result stream (exit {result.returncode})')
    write_junit(payload, nonce, root, xml, result.returncode)
    totals, reds = report(xml)
    print(f'{root.name}: {totals}')
    return reds


def test_counts(xml):
    return Counter(case.attrib['file'] for case in ET.parse(xml).getroot().iter('testcase'))


def test_count_drops(baseline, candidate):
    return sorted(name for name, count in baseline.items() if candidate[name] < count)


def main(base, head, repo, base_sha, head_sha, approved_patch, *, require_full_name=False):
    repo = repo if require_full_name else qualified_repo(repo)
    try:
        config = load_target(repo)
    except TargetConfigError as exc:
        print(f'pair failed: {exc}', file=sys.stderr)
        return 1
    approved = bool(approved_patch) and approved_patch == in_checkout(head, base_sha, head_sha)
    base_tests = selected_test_files(base, base_sha, config.test_paths)
    head_tests = selected_test_files(head, head_sha, config.test_paths)
    with tempfile.TemporaryDirectory(prefix='gateway-pair-') as directory:
        base_xml = Path(directory) / 'base.xml'
        head_xml = Path(directory) / 'head.xml'
        baseline = run_suite(base, base_xml, config.command, base_tests, repo=repo)
        base_counts = test_counts(base_xml)
        candidate = run_suite(head, head_xml, config.command, head_tests, repo=repo)
        head_counts = test_counts(head_xml)
    drops = test_count_drops(base_counts, head_counts)
    for name in drops:
        status = 'APPROVED TEST COUNT DROP' if approved else 'TEST COUNT DROP'
        print(f'{status}: {name!r}: {base_counts[name]} -> {head_counts[name]}')
    for node in sorted(candidate & baseline):
        print(f'PRE-EXISTING: {node!r}')
    for node in sorted(candidate - baseline):
        print(f'NEW RED: {node!r}')
    return int(bool(candidate - baseline or (drops and not approved)))


if __name__ == '__main__':
    try:
        _, base, head, repo, base_sha, head_sha, approved_patch = sys.argv
        raise SystemExit(main(Path(base), Path(head), repo, base_sha, head_sha, approved_patch,
                              require_full_name=True))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, ET.ParseError) as exc:
        print(f'pair failed: {str(exc)!r}', file=sys.stderr)
        raise SystemExit(2)
