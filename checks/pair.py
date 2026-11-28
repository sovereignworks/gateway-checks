from collections import Counter
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
from time import monotonic
import xml.etree.ElementTree as ET

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from checks.pytest_junit import group_test_files, validate_selected_files
from checks.suite_compare import report
from checks.targets import TargetConfigError, load_target, matches_path
from checks.test_edits import in_checkout


CHECKS = Path(__file__).resolve().parent
SIDE_TIMEOUT = 900
RESULT_LIMIT = 32 * 1024 * 1024
INVALID_XML = re.compile(r'[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]')


class PackageTimeout(RuntimeError):
    pass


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


def junit_cases(payload, nonce, root, returncode, selected=None):
    record = json.loads(payload)
    if not isinstance(record, dict) or record.get('nonce') != nonce:
        raise ValueError('invalid result stream nonce')
    cases = record.get('cases')
    if not isinstance(cases, list) or not cases:
        raise ValueError('result stream contains no test cases')
    elements = []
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
                not (root / path).resolve().is_relative_to(root) or
                (selected is not None and attributes['file'] not in selected)):
            raise ValueError('invalid testcase source')
        outcomes = case.get('outcomes')
        if not isinstance(outcomes, list):
            raise ValueError('invalid testcase outcomes')
        element = ET.Element('testcase', attributes)
        elements.append(element)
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
    return elements


def uv_invocation(root, package, config):
    label = f'{root.name}: package {package.name}'
    uv = config.uv
    settings = config.packages.get(package.name)
    if settings is None:
        raise RuntimeError(f'{label}: missing trusted uv package settings')
    if not uv.bin.is_file() or not os.access(uv.bin, os.X_OK):
        raise RuntimeError(f'{label}: uv binary missing or not executable: {uv.bin}')
    if not uv.cache_dir.is_dir():
        raise RuntimeError(f'{label}: uv cache directory missing: {uv.cache_dir}')
    if not uv.python.is_file() or not os.access(uv.python, os.X_OK):
        raise RuntimeError(f'{label}: trusted Python interpreter missing or not executable: {uv.python}')

    cwd = package if settings.uv_project == 'standalone' else root
    for filename in ('pyproject.toml', 'uv.lock'):
        if not (cwd / filename).is_file():
            raise RuntimeError(f'{label}: uv project file missing: {cwd / filename}')
    argv = [
        str(uv.bin), 'run', '--offline', '--frozen', '--no-config', '--no-default-groups',
        '--python', str(uv.python),
    ]
    if settings.uv_project == 'workspace':
        argv.extend(('--package', settings.uv_package))
    for flag, names in (('--extra', settings.uv_extras), ('--group', settings.uv_groups)):
        for name in names:
            argv.extend((flag, name))
    argv.extend(('--', 'python', '-I', '-B', '{checks}/pytest_junit.py', '{junit}'))
    return cwd, argv, label


def run_uv_process(argv, timeout, **kwargs):
    # uv spawns Python, so the side deadline must stop both processes.
    with subprocess.Popen(argv, start_new_session=True, **kwargs) as process:
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise


def run_command(cwd, xml, command, env, deadline, limit, *, uv_label=None):
    scratch_parent = xml.parent if uv_label is not None else None
    with tempfile.TemporaryDirectory(prefix='gateway-child-', dir=scratch_parent) as child_directory:
        env = dict(env, HOME=child_directory, TMPDIR=child_directory, PYTHONDONTWRITEBYTECODE='1')
        if xml.is_relative_to(Path(child_directory)):
            raise ValueError('JUnit path must be outside the child directories')
        if uv_label is not None:
            # Keep installed metadata and runner plugins outside the checkout source paths.
            env['UV_PROJECT_ENVIRONMENT'] = str(Path(child_directory) / 'venv')
        nonce = secrets.token_hex(32)
        fd = os.memfd_create(f'gateway-results-{nonce}', os.MFD_CLOEXEC)
        try:
            sink = f'{fd}:{nonce}'
            argv = [arg.replace('{checks}', str(CHECKS)).replace('{junit}', sink) for arg in command]
            timeout = SIDE_TIMEOUT if deadline is None else deadline - monotonic()
            if timeout <= 0:
                raise subprocess.TimeoutExpired(argv, SIDE_TIMEOUT)
            kwargs = dict(cwd=cwd, env=env, pass_fds=(fd,),
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if uv_label is None:
                returncode = subprocess.run(argv, timeout=timeout, **kwargs).returncode
            else:
                try:
                    returncode = run_uv_process(argv, timeout, **kwargs)
                except OSError as exc:
                    raise RuntimeError(f'{uv_label}: cannot run offline uv: {exc}') from exc
            if os.fstat(fd).st_size > limit:
                raise ValueError('result stream exceeds the size limit')
            payload = os.pread(fd, limit + 1, 0)
        finally:
            os.close(fd)
    if not payload or len(payload) > limit:
        command_label = f'{cwd.name}: test command' if uv_label is None else f'{uv_label}: offline uv/pytest'
        raise RuntimeError(f'{command_label} produced no usable result stream (exit {returncode})')
    return payload, nonce, returncode


def run_suite(root, xml, command, selected=None, *, repo=None):
    root = root.resolve()
    xml = xml.resolve()
    if xml.is_relative_to(root):
        raise ValueError('JUnit path must be outside the child directories')
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ}
    config = None
    if repo is not None:
        repo = qualified_repo(repo)
        config = load_target(repo)
        env['GATEWAY_TARGET_REPO'] = repo

    uv = config.uv if config is not None else None
    grouped = config is not None and config.packages is not None
    deadline = None
    if grouped:
        deadline = monotonic() + SIDE_TIMEOUT
        if selected is None:
            raise RuntimeError(f'{root.name}: no usable result stream without a package test selection')
        groups = group_test_files(root, validate_selected_files(root, selected))
        env['GATEWAY_CHECKOUT_ROOT'] = str(root)
    else:
        groups = {root: selected}

    suite = ET.Element('testsuite', name='unittest')
    limit = RESULT_LIMIT
    for done, (cwd, paths) in enumerate(groups.items()):
        if paths is not None:
            env['GATEWAY_SELECTED_TESTS'] = json.dumps(paths)
        run_cwd, package_command, uv_label = cwd, command, None
        if uv is not None:
            run_cwd, package_command, uv_label = uv_invocation(root, cwd, config)
            env.update(
                UV_OFFLINE='1', UV_CACHE_DIR=str(uv.cache_dir), UV_NO_CONFIG='1',
                UV_PYTHON=str(uv.python), UV_PYTHON_DOWNLOADS='never',
                UV_PYTHON_PREFERENCE='only-system', GATEWAY_PYTEST_PACKAGE_DIR=str(cwd),
            )
        try:
            payload, nonce, returncode = run_command(
                run_cwd, xml, package_command, env, deadline, limit, uv_label=uv_label,
            )
        except subprocess.TimeoutExpired as exc:
            if deadline is None:
                raise
            elapsed = SIDE_TIMEOUT + (monotonic() - deadline)
            raise PackageTimeout(
                f'{root.name}: package {cwd.name} timed out '
                f'(side cap {SIDE_TIMEOUT} s, {elapsed:.0f} s used; '
                f'{done} of {len(groups)} packages done): FAILED'
            ) from exc
        suite.extend(junit_cases(payload, nonce, root, returncode, set(paths) if grouped else None))
        limit -= len(payload)
    suite.set('tests', str(len(suite)))
    with xml.open('xb') as output:
        ET.ElementTree(suite).write(output, encoding='utf-8', xml_declaration=True)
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
    try:
        with tempfile.TemporaryDirectory(prefix='gateway-pair-') as directory:
            base_xml = Path(directory) / 'base.xml'
            head_xml = Path(directory) / 'head.xml'
            baseline = run_suite(base, base_xml, config.command, base_tests, repo=repo)
            base_counts = test_counts(base_xml)
            candidate = run_suite(head, head_xml, config.command, head_tests, repo=repo)
            head_counts = test_counts(head_xml)
    except PackageTimeout as exc:
        print(exc, file=sys.stderr)
        return 2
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

