import argparse
from collections import Counter, deque
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from time import monotonic
import tomllib
import xml.etree.ElementTree as ET

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from checks.pytest_junit import group_test_files, validate_selected_files
from checks.suite_compare import report
from checks.targets import (
    DEFAULT_SIDE_TIMEOUT, METADATA_PATHS, TargetConfigError, is_package_metadata, load_target,
    matches_path, valid_uv_name,
)
from checks.test_edits import in_checkout


CHECKS = Path(__file__).resolve().parent
RESULT_LIMIT = 32 * 1024 * 1024
PAIR_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError, ET.ParseError)
OUTPUT_CAPTURE_BYTES = 64 * 1024
OUTPUT_READ_CHUNK = 8192
OUTPUT_FINISH_TIMEOUT = 2.0
OUTPUT_TAIL_BYTES = 8192
OUTPUT_TAIL_LINES = 40
REDACTION_MIN_LENGTH = 6
REDACTION_TOKEN_CHAR = r'[A-Za-z0-9_+/=.-]'
ANSI_ESCAPE = re.compile(
    rb'\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\|$)|[PX^_][^\x1b]*(?:\x1b\\|$)|'
    rb'\[[0-?]*[ -/]*[@-~]|[ -/]*[0-~])'
)
ENV_ASSIGNMENT = re.compile(r'^\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*=')
SECRET_ENV_NAME = re.compile(
    r'TOKEN|SECRET|KEY|PASS|PASSWORD|BEARER|AUTH|DSN|CREDENTIAL|COOKIE|SESSION|PRIVATE|SIGNATURE',
    re.IGNORECASE,
)
INVALID_XML = re.compile(r'[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]')
REQUIREMENT_NAME = re.compile(r'\s*([A-Za-z0-9._-]+)(?=\s*(?:$|[\[(@;!<=>~]))')


class PackageTimeout(RuntimeError):
    pass


def qualified_repo(repo):
    # Keep the existing first-use caller and Python call sites accepting short names.
    return repo if '/' in repo else f'sovereignworks/{repo}'


def test_command(repo):
    return list(load_target(qualified_repo(repo)).command)

test_command.__test__ = False


def reject_package_metadata(root):
    entries = subprocess.check_output(
        ['git', 'ls-files', '--cached', '--full-name', '-z'],
        cwd=root, timeout=300,
    )
    paths = (os.fsdecode(entry) for entry in entries.split(b'\0') if entry)
    metadata = sorted({path for path in paths if is_package_metadata(path)})
    if metadata:
        raise ValueError(f'{root.name}: checkout contains tracked package metadata: {metadata!r}')


def canonical_project_name(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def requirement_names(path, field, requirements):
    if not isinstance(requirements, list):
        raise ValueError(f'{path!r} has an invalid {field} list')
    names = set()
    for requirement in requirements:
        match = REQUIREMENT_NAME.match(requirement) if isinstance(requirement, str) else None
        if match is None or not valid_uv_name(match[1]):
            raise ValueError(f'{path!r} has an invalid {field} requirement {requirement!r}')
        names.add(canonical_project_name(match[1]))
    return names


def project_dependencies(path, manifest):
    data = tomllib.loads(manifest.decode('utf-8'))
    project = data.get('project')
    if not isinstance(project, dict) or not valid_uv_name(project.get('name')):
        raise ValueError(f'{path!r} has an invalid [project] name')
    canonical = canonical_project_name(project['name'])

    dynamic = project.get('dynamic', [])
    if not isinstance(dynamic, list) or 'dependencies' in dynamic or 'optional-dependencies' in dynamic:
        raise ValueError(f'{path!r} has no static project dependency list')
    dependencies = requirement_names(path, '[project].dependencies', project.get('dependencies', []))

    optional = project.get('optional-dependencies', {})
    if not isinstance(optional, dict):
        raise ValueError(f'{path!r} has an invalid [project.optional-dependencies] table')
    for extra, requirements in optional.items():
        if not valid_uv_name(extra):
            raise ValueError(f'{path!r} has an invalid optional-dependencies extra {extra!r}')
        dependencies.update(requirement_names(path, f'[project.optional-dependencies].{extra}', requirements))

    groups = data.get('dependency-groups', {})
    if not isinstance(groups, dict):
        raise ValueError(f'{path!r} has an invalid [dependency-groups] table')
    canonical_groups = {}
    for group in groups:
        if not valid_uv_name(group):
            raise ValueError(f'{path!r} has an invalid dependency-groups name {group!r}')
        canonical_group = canonical_project_name(group)
        if canonical_group in canonical_groups:
            raise ValueError(f'{path!r} declares duplicate dependency group {canonical_group!r}')
        canonical_groups[canonical_group] = group
    for group, items in groups.items():
        if not isinstance(items, list):
            raise ValueError(f'{path!r} has an invalid [dependency-groups].{group} list')
        for item in items:
            if isinstance(item, dict):
                if (set(item.keys()) != {'include-group'} or
                        not isinstance(item['include-group'], str) or
                        not valid_uv_name(item['include-group']) or
                        canonical_project_name(item['include-group']) not in canonical_groups):
                    raise ValueError(f'{path!r} has an invalid dependency-groups entry {item!r}')
                continue
            dependencies.update(requirement_names(path, f'[dependency-groups].{group}', [item]))
    return canonical, dependencies


def workspace_dependents(base, base_sha):
    entries = subprocess.check_output(
        ['git', 'ls-tree', '--full-tree', '-r', '-z', base_sha, '--', 'packages'],
        cwd=base, timeout=300,
    )
    projects = {}
    for entry in entries.split(b'\0'):
        if not entry:
            continue
        header, name = entry.split(b'\t', 1)
        path = os.fsdecode(name)
        parts = path.split('/')
        if len(parts) != 3 or parts[0] != 'packages' or parts[2] != 'pyproject.toml':
            continue
        mode, kind, oid = header.split()
        if mode not in (b'100644', b'100755') or kind != b'blob':
            raise ValueError(f'{path!r} is not a regular project manifest')
        manifest = subprocess.check_output(
            ['git', 'cat-file', 'blob', oid.decode('ascii')], cwd=base, timeout=300,
        )
        canonical, dependencies = project_dependencies(path, manifest)
        if canonical in projects:
            raise ValueError(f'{path!r} declares duplicate workspace project {canonical!r}')
        projects[canonical] = (parts[1], dependencies)

    if not projects:
        raise ValueError('no workspace project manifests in the base tree')
    dependents = {directory: set() for directory, _ in projects.values()}
    for directory, dependencies in projects.values():
        for dependency in dependencies & projects.keys():
            dependency_directory, _ = projects[dependency]
            if dependency_directory != directory:
                dependents[dependency_directory].add(directory)
    return dependents


def is_no_test_path(path, no_test_paths):
    return any(matches_path(path, pattern) for pattern in no_test_paths)


def changed_packages(base, head, base_sha, head_sha, *, no_test_paths=()):
    entries = subprocess.check_output(
        ['git', 'diff', '--name-only', '-z', '--no-renames', base_sha, head_sha, '--'],
        cwd=head, timeout=300,
    )
    changed = [os.fsdecode(entry) for entry in entries.split(b'\0') if entry]
    if not changed:
        return None
    if no_test_paths and all(is_no_test_path(path, no_test_paths) for path in changed):
        return set()
    packages = set()
    for path in changed:
        if no_test_paths and is_no_test_path(path, no_test_paths):
            continue
        parts = path.split('/', 2)
        if len(parts) < 3 or parts[0] != 'packages' or not parts[1]:
            return None
        packages.add(parts[1])
    if not packages:
        return None

    try:
        dependents = workspace_dependents(base, base_sha)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'{base.name}: selecting all packages after a workspace graph read failed ({str(exc)!r})',
              file=sys.stderr)
        return None

    pending = list(packages)
    while pending:
        for dependent in dependents.get(pending.pop(), ()):
            if dependent not in packages:
                packages.add(dependent)
                pending.append(dependent)
    return packages


def selected_test_files(root, sha, patterns, *, packages=None, allow_empty=False):
    if not patterns:
        return None
    entries = subprocess.check_output(
        ['git', 'ls-tree', '--full-tree', '-r', '--name-only', '-z', sha],
        cwd=root, timeout=300,
    )
    paths = (os.fsdecode(entry) for entry in entries.split(b'\0') if entry)
    if packages is not None:
        prefixes = tuple(f'packages/{name}/' for name in sorted(packages))
        paths = (path for path in paths if path.startswith(prefixes))
    selected = sorted(path for path in paths if any(matches_path(path, pattern) for pattern in patterns))
    if not selected and not allow_empty:
        raise ValueError(f'{root.name}: test.paths matched no tracked files')
    return selected


def junit_cases(payload, nonce, root, returncode, selected=None):
    record = json.loads(payload)
    if not isinstance(record, dict) or record.get('nonce') != nonce:
        raise ValueError('invalid result stream nonce')
    elements, red = case_elements(record.get('cases'), root, selected)
    if returncode not in (0, 1, 2) or bool(returncode) != red:
        raise RuntimeError('result stream does not account for the test command exit status')
    return elements


def case_elements(cases, root, selected):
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
    return elements, red


def checkout_commit(checkout):
    return subprocess.check_output(
        ['git', 'rev-parse', '--verify', 'HEAD'], cwd=checkout, timeout=300, text=True,
    ).strip()


@dataclass
class BaseResults:
    repo: str
    base_sha: str
    checks_sha: str
    input_dir: Path | None = None
    output_dir: Path | None = None
    computed: dict = field(default_factory=dict, init=False)

    def identity(self, package):
        return {
            'schema': 1, 'repo': self.repo, 'base_sha': self.base_sha,
            'checks_sha': self.checks_sha, 'package': package,
        }

    def reuse(self, package, root, selected, limit):
        if self.input_dir is None:
            return None
        path = self.input_dir / f'{package}.json'
        try:
            with open(path, 'rb', opener=lambda name, flags: os.open(
                name, flags | os.O_NOFOLLOW | os.O_NONBLOCK,
            )) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return None
                payload = stream.read(2 * RESULT_LIMIT + 1)
            if len(payload) > 2 * RESULT_LIMIT:
                return None
            record = json.loads(payload)
            if (not isinstance(record, dict) or type(record.get('schema')) is not int or
                    any(record.get(key) != value for key, value in self.identity(package).items())):
                return None
            elements, _ = case_elements(record.get('cases'), root, selected)
            counts = record.get('counts')
            if (not isinstance(counts, dict) or any(type(count) is not int for count in counts.values())
                    or counts != Counter(case.attrib['file'] for case in elements)):
                return None
            used = len(json.dumps({'nonce': '0' * 64, 'cases': record['cases']}))
            return (elements, used) if used <= limit else None
        except (OSError, ValueError, RuntimeError):
            return None

    def remember(self, package, elements):
        if self.output_dir is None:
            return
        cases = [
            {**case.attrib, 'outcomes': [[outcome.tag, outcome.text] for outcome in case]}
            for case in elements
        ]
        cases.sort(key=lambda case: (case['file'], case['classname'], case['name']))
        self.computed[package] = {
            **self.identity(package),
            'cases': cases,
            'counts': dict(Counter(case['file'] for case in cases)),
        }

    def publish(self):
        records, self.computed = self.computed, {}
        for package, record in records.items():
            self.output_dir.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode='w', encoding='utf-8', dir=self.output_dir, delete=False,
                ) as stream:
                    temporary = Path(stream.name)
                    json.dump(record, stream, sort_keys=True, separators=(',', ':'))
                    stream.write('\n')
                temporary.replace(self.output_dir / f'{package}.json')
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)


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
    for flag, names in (
        ('--extra', settings.uv_extras),
        ('--group', settings.uv_groups),
        ('--with', settings.uv_with),
    ):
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


class BoundedOutputCapture:
    def __init__(self, path, limit=OUTPUT_CAPTURE_BYTES):
        if limit <= 0:
            raise ValueError('output capture limit must be positive')
        self.name = str(path)
        self.limit = limit
        self._chunks = deque()
        self._buffered = 0
        self.peak_buffered = 0
        self._total_bytes = 0
        self._truncated = False
        self._lock = threading.Lock()
        self._read_fd = None
        self._write_fd = None
        self._stop_r = None
        self._stop_w = None
        self._finished = False
        self._closed = False
        try:
            self._read_fd, self._write_fd = os.pipe()
            self._stop_r, self._stop_w = os.pipe()
            os.set_blocking(self._read_fd, False)
            os.set_blocking(self._stop_r, False)
            self._thread = threading.Thread(
                target=self._drain,
                name='gateway-output-capture',
                daemon=True,
            )
            self._thread.start()
        except BaseException:
            self._close_fds()
            raise

    def fileno(self):
        if self._write_fd is None:
            raise ValueError('output capture write end is closed')
        return self._write_fd

    @property
    def retained_bytes(self):
        with self._lock:
            return self._buffered

    @property
    def total_bytes(self):
        with self._lock:
            return self._total_bytes

    def _append(self, chunk):
        with self._lock:
            self._total_bytes += len(chunk)
            if len(chunk) >= self.limit:
                if self._buffered > 0 or len(chunk) > self.limit:
                    self._truncated = True
                self._chunks.clear()
                self._chunks.append(chunk[-self.limit:])
                self._buffered = self.limit
            else:
                self._chunks.append(chunk)
                self._buffered += len(chunk)
                while self._buffered > self.limit:
                    excess = self._buffered - self.limit
                    head = self._chunks[0]
                    if len(head) <= excess:
                        self._chunks.popleft()
                        self._buffered -= len(head)
                    else:
                        self._chunks[0] = head[excess:]
                        self._buffered -= excess
                    self._truncated = True
            if self._buffered > self.peak_buffered:
                self.peak_buffered = self._buffered

    def _drain(self):
        read_fd = self._read_fd
        stop_r = self._stop_r
        with selectors.DefaultSelector() as selector:
            selector.register(read_fd, selectors.EVENT_READ)
            selector.register(stop_r, selectors.EVENT_READ)
            while True:
                try:
                    events = selector.select()
                except (InterruptedError, OSError, ValueError):
                    break
                ready = {key.fileobj for key, _ in events}
                if stop_r in ready:
                    break
                if read_fd in ready:
                    try:
                        chunk = os.read(read_fd, OUTPUT_READ_CHUNK)
                    except BlockingIOError:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    self._append(chunk)

    def _close_fd(self, attr):
        fd = getattr(self, attr)
        if fd is not None:
            setattr(self, attr, None)
            try:
                os.close(fd)
            except OSError:
                pass

    def _close_fds(self):
        for attr in ('_write_fd', '_read_fd', '_stop_r', '_stop_w'):
            self._close_fd(attr)

    def finish(self, timeout=OUTPUT_FINISH_TIMEOUT):
        if self._finished:
            return
        self._finished = True
        self._close_fd('_write_fd')
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            if self._stop_w is not None:
                try:
                    os.write(self._stop_w, b'\0')
                except OSError:
                    pass
            self._thread.join(timeout=1.0)
        if not self._thread.is_alive():
            self._close_fd('_read_fd')
            self._close_fd('_stop_r')
            self._close_fd('_stop_w')

    def tail_bytes(self):
        self.finish()
        with self._lock:
            return b''.join(self._chunks), self._truncated

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.finish()
        with self._lock:
            self._chunks.clear()
            self._buffered = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def env_redactions(env=None):
    values = {}
    sources = (env or {}, os.environ)
    for secret_only in (True, False):
        for source in sources:
            for name in sorted(source):
                value = source[name]
                if not (isinstance(name, str) and isinstance(value, str)) or not value:
                    continue
                is_secret = bool(SECRET_ENV_NAME.search(name))
                if secret_only:
                    if is_secret:
                        values.setdefault(value, name)
                elif not is_secret and len(value) >= REDACTION_MIN_LENGTH:
                    values.setdefault(value, name)
    return values


def has_oversized_secret(env, window):
    for source in (env or {}, os.environ):
        for name, value in source.items():
            if (isinstance(name, str) and isinstance(value, str) and
                    SECRET_ENV_NAME.search(name) and
                    len(value.encode('utf-8', errors='surrogateescape')) > window):
                return True
    return False


def redact_values(text, values):
    if not values or not text:
        return text
    ordered = sorted(values, key=len, reverse=True)
    parts = []
    for value in ordered:
        escaped = re.escape(value)
        if len(value) < REDACTION_MIN_LENGTH:
            parts.append(rf'(?<!{REDACTION_TOKEN_CHAR}){escaped}(?!{REDACTION_TOKEN_CHAR})')
        else:
            parts.append(escaped)
    pattern = re.compile('|'.join(parts))
    return pattern.sub(lambda match: f'<env:{values[match.group(0)]}>', text)


def output_tail(log, env=None):
    if hasattr(log, 'tail_bytes'):
        data, truncated = log.tail_bytes()
        total_bytes = log.total_bytes
        window = log.limit
    else:
        log.flush()
        window = OUTPUT_CAPTURE_BYTES
        size = os.fstat(log.fileno()).st_size
        total_bytes = size
        offset = max(0, size - window)
        data = os.pread(log.fileno(), size - offset, offset)
        truncated = offset > 0
    if truncated:
        return f'output tail suppressed: capture truncated ({total_bytes} bytes seen)'
    if has_oversized_secret(env, window):
        return 'output tail suppressed: secret longer than window'
    if not data:
        return ''
    values = env_redactions(env)
    text = ANSI_ESCAPE.sub(b'', data).decode('utf-8', errors='replace')
    kept = ''.join(line for line in text.splitlines(keepends=True) if not ENV_ASSIGNMENT.match(line))
    lines = redact_values(kept, values).splitlines()
    tail = '\n'.join(lines[-OUTPUT_TAIL_LINES:])
    encoded = tail.encode('utf-8')
    if len(encoded) > OUTPUT_TAIL_BYTES:
        tail = encoded[-OUTPUT_TAIL_BYTES:].decode('utf-8', errors='ignore')
    return tail


def run_command(cwd, xml, command, env, deadline, limit, *, root, selected=None, uv_label=None,
                side_timeout=DEFAULT_SIDE_TIMEOUT):
    scratch_parent = xml.parent if uv_label is not None else None
    with tempfile.TemporaryDirectory(prefix='gateway-child-', dir=scratch_parent) as child_directory, \
            ExitStack() as resources:
        env = dict(env, HOME=child_directory, TMPDIR=child_directory, PYTHONDONTWRITEBYTECODE='1')
        if xml.is_relative_to(Path(child_directory)):
            raise ValueError('JUnit path must be outside the child directories')
        if uv_label is not None:
            # Keep the virtual environment outside the checkout.
            env['UV_PROJECT_ENVIRONMENT'] = str(Path(child_directory) / 'venv')
        nonce = secrets.token_hex(32)
        fd = os.memfd_create(f'gateway-results-{nonce}', os.MFD_CLOEXEC)
        try:
            sink = f'{fd}:{nonce}'
            argv = [arg.replace('{checks}', str(CHECKS)).replace('{junit}', sink) for arg in command]
            timeout = side_timeout if deadline is None else deadline - monotonic()
            if timeout <= 0:
                raise subprocess.TimeoutExpired(argv, side_timeout)
            kwargs = dict(cwd=cwd, env=env, pass_fds=(fd,),
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log = None
            command_label = f'{cwd.name}: test command'
            if deadline is not None:
                log = resources.enter_context(BoundedOutputCapture(Path(child_directory) / 'process.log'))
                kwargs.update(stdout=log, stderr=subprocess.STDOUT)
                command_label = f'{uv_label}: offline uv/pytest' if uv_label is not None else (
                    f'{root.name}: package {cwd.name}: pytest'
                )
            try:
                if uv_label is None:
                    returncode = subprocess.run(argv, timeout=timeout, **kwargs).returncode
                else:
                    returncode = run_uv_process(argv, timeout, **kwargs)
            except subprocess.TimeoutExpired as exc:
                if log is not None:
                    exc.output = output_tail(log, env)
                raise
            except OSError as exc:
                if uv_label is None:
                    raise
                raise RuntimeError(f'{uv_label}: cannot run offline uv: {exc}') from exc

            no_stream = f'{command_label} produced no usable result stream (exit {returncode})'
            try:
                if os.fstat(fd).st_size > limit:
                    raise ValueError('result stream exceeds the size limit')
                payload = os.pread(fd, limit + 1, 0)
                if not payload or len(payload) > limit:
                    raise RuntimeError(no_stream if log is None else 'result stream is empty or oversized')
                return junit_cases(payload, nonce, root, returncode, selected), len(payload)
            except (ValueError, RuntimeError) as exc:
                if log is None:
                    raise
                tail = output_tail(log, env)
                detail = f'\n{tail}' if tail else ''
                raise RuntimeError(f'{no_stream}: {exc}{detail}') from exc
        finally:
            os.close(fd)


_active_base_results: ContextVar[BaseResults | None] = ContextVar('active_base_results', default=None)


def run_base_suite(root, xml, command, selected, repo, results):
    token = _active_base_results.set(results)
    try:
        return run_suite(root, xml, command, selected, repo=repo)
    finally:
        _active_base_results.reset(token)


def run_suite(root, xml, command, selected=None, *, repo=None):
    base_results = _active_base_results.get()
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
    side_timeout = config.side_timeout_s if config is not None else DEFAULT_SIDE_TIMEOUT
    timeout_options = {'side_timeout': side_timeout} if side_timeout != DEFAULT_SIDE_TIMEOUT else {}
    deadline = None
    if grouped:
        deadline = monotonic() + side_timeout
        if selected is None:
            raise RuntimeError(f'{root.name}: no usable result stream without a package test selection')
        if selected == [] and config.select == 'changed-packages':
            groups = {}
        else:
            groups = group_test_files(
                root, validate_selected_files(root, selected), package_settings=config.packages,
            )
        env['GATEWAY_CHECKOUT_ROOT'] = str(root)
    else:
        groups = {root: selected}

    suite = ET.Element('testsuite', name='unittest')
    limit = RESULT_LIMIT
    for done, (cwd, paths) in enumerate(groups.items()):
        selected_paths = set(paths) if grouped else None
        if base_results is not None:
            reused = base_results.reuse(cwd.name, root, selected_paths, limit)
            if reused is not None:
                print(f'{root.name}: package {cwd.name}: reused exact base result')
                cases, used = reused
                suite.extend(cases)
                limit -= used
                continue
            print(f'{root.name}: package {cwd.name}: running base tests')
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
            cases, used = run_command(
                run_cwd, xml, package_command, env, deadline, limit,
                root=root, selected=selected_paths, uv_label=uv_label, **timeout_options,
            )
        except subprocess.TimeoutExpired as exc:
            if deadline is None:
                raise
            elapsed = side_timeout + (monotonic() - deadline)
            tail = f'\n{exc.output!r}' if exc.output else ''
            raise PackageTimeout(
                f'{root.name}: package {cwd.name} timed out '
                f'(side cap {side_timeout} s, {elapsed:.0f} s used; '
                f'{done} of {len(groups)} packages done): FAILED{tail}'
            ) from exc
        if base_results is not None and base_results.output_dir is not None:
            base_results.remember(cwd.name, cases)
        suite.extend(cases)
        limit -= used
    suite.set('tests', str(len(suite)))
    with xml.open('xb') as output:
        ET.ElementTree(suite).write(output, encoding='utf-8', xml_declaration=True)
    totals, reds = report(xml)
    print(f'{root.name}: {totals}')
    return reds


def test_counts(xml):
    return Counter(case.attrib['file'] for case in ET.parse(xml).getroot().iter('testcase'))

test_counts.__test__ = False


def test_count_drops(baseline, candidate):
    return sorted(name for name, count in baseline.items() if candidate[name] < count)

test_count_drops.__test__ = False


def select_pair_tests(base, head, base_sha, head_sha, config):
    selection = {}
    if config.select == 'changed-packages':
        packages = changed_packages(
            base, head, base_sha, head_sha, no_test_paths=config.no_test_paths,
        )
        if packages == set():
            return [], []
        selection = {'packages': packages, 'allow_empty': True}
    base_tests = selected_test_files(base, base_sha, config.test_paths, **selection)
    head_tests = selected_test_files(head, head_sha, config.test_paths, **selection)
    if selection and selection['packages'] is not None and not (base_tests or head_tests):
        print(
            f'{base.name}: computed test selection is empty for a non-empty diff; selecting all packages',
            file=sys.stderr,
        )
        selection['packages'] = None
        base_tests = selected_test_files(base, base_sha, config.test_paths, **selection)
        head_tests = selected_test_files(head, head_sha, config.test_paths, **selection)
    if selection and selection['packages'] is None and not (base_tests or head_tests):
        raise ValueError('test.paths matched no tracked files in either checkout')
    return base_tests, head_tests


def package_names(paths):
    names = set()
    for path in paths:
        parts = path.split('/', 2)
        if len(parts) != 3 or parts[0] != 'packages' or not valid_uv_name(parts[1]):
            raise ValueError(f'invalid selected package test path: {path!r}')
        names.add(parts[1])
    return names


def list_packages(checkout, repo, base_sha, head_sha):
    config = load_target(repo)
    if config.packages is None:
        raise ValueError('--packages requires a package target')
    base_tests, head_tests = select_pair_tests(checkout, checkout, base_sha, head_sha, config)
    base_names = package_names(base_tests)
    return [
        {'package': name, 'has_base': name in base_names}
        for name in sorted(base_names | package_names(head_tests))
    ]


def base_only(checkout, repo, sha, output_dir):
    repo = qualified_repo(repo)
    config = load_target(repo)
    if config.packages is None or checkout_commit(checkout) != sha:
        raise ValueError('--base-only requires a package checkout at the requested SHA')
    reject_package_metadata(checkout)
    checkout = checkout.resolve()
    selected = selected_test_files(checkout, sha, config.test_paths)
    groups = group_test_files(
        checkout, validate_selected_files(checkout, selected), package_settings=config.packages,
    )
    results = BaseResults(repo, sha, checkout_commit(CHECKS), output_dir=output_dir)
    failed = False
    with tempfile.TemporaryDirectory(prefix='gateway-base-only-') as directory:
        for index, (package, tests) in enumerate(groups.items()):
            try:
                run_base_suite(checkout, Path(directory) / f'{index}.xml', config.command, tests,
                               repo, results)
                results.publish()
            except PAIR_ERRORS as exc:
                print(f'base-only: package {package.name}: {exc}', file=sys.stderr)
                failed = True
    return int(failed)


def main(base, head, repo, base_sha, head_sha, approved_patch, *, require_full_name=False,
         package=None):
    repo = repo if require_full_name else qualified_repo(repo)
    try:
        config = load_target(repo)
    except TargetConfigError as exc:
        print(f'pair failed: {exc}', file=sys.stderr)
        return 1
    if config.packages is not None:
        # Inspect both indexes before either test command can change the checkouts.
        reject_package_metadata(base)
        reject_package_metadata(head)
    approved = bool(approved_patch) and approved_patch == in_checkout(head, base_sha, head_sha)
    base_tests, head_tests = select_pair_tests(base, head, base_sha, head_sha, config)
    if package is not None:
        if config.packages is None or package not in (
            package_names(base_tests) | package_names(head_tests)
        ):
            raise ValueError(f'package {package!r} is outside the pair selection')
        prefix = f'packages/{package}/'
        base_tests = [path for path in base_tests if path.startswith(prefix)]
        head_tests = [path for path in head_tests if path.startswith(prefix)]
    if base_tests == head_tests == []:
        print('no tests needed: docs-only')
        return 0

    results = None
    if config.packages is not None:
        input_dir = os.environ.get('GATEWAY_BASE_RESULTS_IN')
        if input_dir:
            if checkout_commit(base) != base_sha:
                raise ValueError('base result caching requires a checkout at the requested base SHA')
            results = BaseResults(
                repo, base_sha, checkout_commit(CHECKS), input_dir=Path(input_dir),
            )
    try:
        with tempfile.TemporaryDirectory(prefix='gateway-pair-') as directory:
            base_xml = Path(directory) / 'base.xml'
            head_xml = Path(directory) / 'head.xml'
            baseline = run_base_suite(base, base_xml, config.command, base_tests, repo, results)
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
    if config.packages is not None and base_tests is not None and head_tests is not None:
        base_files, head_files = set(base_tests), set(head_tests)
        for name in sorted(base_files - head_files - set(drops)):
            print(f'BASE-ONLY TEST FILE: {name!r}')
        for name in sorted(head_files - base_files):
            print(f'CANDIDATE-ONLY TEST FILE: {name!r}')
    for node in sorted(candidate & baseline):
        print(f'PRE-EXISTING: {node!r}')
    for node in sorted(candidate - baseline):
        print(f'NEW RED: {node!r}')
    return int(bool(candidate - baseline or (drops and not approved)))


def cli(argv):
    parser = argparse.ArgumentParser(prog='pair.py')
    if argv[:1] == ['--base-only']:
        parser.add_argument('checkout', type=Path)
        parser.add_argument('repo')
        parser.add_argument('sha')
        parser.add_argument('--out', required=True, type=Path)
        args = parser.parse_args(argv[1:])
        try:
            return base_only(args.checkout, args.repo, args.sha, args.out)
        except PAIR_ERRORS as exc:
            print(f'base-only failed: {exc}', file=sys.stderr)
            return 1
    if argv[:1] == ['--packages']:
        parser.add_argument('checkout', type=Path)
        parser.add_argument('repo')
        parser.add_argument('base_sha')
        parser.add_argument('head_sha')
        args = parser.parse_args(argv[1:])
        print(json.dumps(list_packages(args.checkout, args.repo, args.base_sha, args.head_sha)))
        return 0

    parser.add_argument('base', type=Path)
    parser.add_argument('head', type=Path)
    parser.add_argument('repo')
    parser.add_argument('base_sha')
    parser.add_argument('head_sha')
    parser.add_argument('approved_patch')
    parser.add_argument('--package')
    args = parser.parse_args(argv)
    return main(args.base, args.head, args.repo, args.base_sha, args.head_sha, args.approved_patch,
                require_full_name=True, package=args.package)


if __name__ == '__main__':
    try:
        raise SystemExit(cli(sys.argv[1:]))
    except PAIR_ERRORS as exc:
        print(f'pair failed: {str(exc)!r}', file=sys.stderr)
        raise SystemExit(2)
