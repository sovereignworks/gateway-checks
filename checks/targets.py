"""Load target policy from the trusted gateway-checks checkout."""
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import math
from pathlib import Path, PureWindowsPath
import re
import shlex
import sys
import tomllib


CHECKS_ROOT = Path(__file__).resolve().parents[1]
SANDBOX_REPO = 'sovereignworks/gateway-sandbox'
REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+')
METADATA_PATHS = ('**/*.dist-info/**', '**/*.egg-info/**')
UV_PROTECTED_DEFAULTS = ('**/uv.lock', '**/uv.toml', '**/.python-version', '**/.python-versions')
PROTECTED_DEFAULTS = (
    '**/conftest.py', '**/pytest.ini', '**/tox.ini', '**/setup.cfg',
    '**/pyproject.toml', *METADATA_PATHS,
    '.github/**', '**/.github/**', '**/CODEOWNERS',
    *UV_PROTECTED_DEFAULTS,
    '**/*requirements*.txt', '**/requirements/**/*.txt', '**/constraints*.txt',
    '**/requirements*.in', '**/setup.py', '**/poetry.lock', '**/Pipfile*',
    '**/package*.json', '**/npm-shrinkwrap.json', '**/.npmrc', '**/yarn.lock',
    '**/.yarnrc.yml', '**/pnpm-lock.yaml',
    '**/Makefile', '**/noxfile.py', '**/Dockerfile*', '**/action.yml',
    '**/action.yaml', '**/scripts/**', '**/.sov-qa/**', '**/rules/**',
)
DEFAULT_SIDE_TIMEOUT = 900
CONFIG_KEYS = {
    'test': {
        'command', 'paths', 'helper_dirs', 'no_test_paths', 'plugins',
        'ini_options', 'packages', 'uv', 'select', 'side_timeout_s',
    },
    'protected': {'paths', 'deploy'},
    'runner': {'label'},
    'approvals': {'dir'},
}
INI_KEYS = {'asyncio_mode', 'markers', 'filterwarnings', 'pythonpath', 'testpaths'}
PACKAGE_KEYS = {
    'testpaths', 'pythonpath', 'markers', 'timeout', 'timeout_method', 'deselect', 'plugins',
    'uv_package', 'uv_extras', 'uv_groups', 'uv_with', 'uv_project',
}
UV_KEYS = {'enabled', 'bin', 'cache_dir', 'python'}
UV_NAME = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?')


class TargetConfigError(ValueError):
    pass


@dataclass(frozen=True)
class PackageSettings:
    ini_options: dict[str, str | tuple[str, ...]]
    deselect: tuple[str, ...]
    plugins: tuple[str, ...]
    uv_package: str
    uv_extras: tuple[str, ...]
    uv_groups: tuple[str, ...]
    uv_project: str
    uv_with: tuple[str, ...] = ()
    explicit_uv_deps: bool = field(default=False, compare=False, repr=False)


@dataclass(frozen=True)
class UvSettings:
    bin: Path
    cache_dir: Path
    python: Path


@dataclass(frozen=True)
class Target:
    command: tuple[str, ...]
    test_paths: tuple[str, ...]
    protected_paths: tuple[str, ...]
    runner_label: str
    approvals_dir: str
    protected_defaults: tuple[str, ...]
    test_helper_dirs: tuple[str, ...]
    plugins: tuple[str, ...]
    ini_options: dict[str, str | tuple[str, ...]]
    packages: dict[str, PackageSettings] | None = None
    uv: UvSettings | None = None
    select: str = 'all'
    no_test_paths: tuple[str, ...] = ()
    side_timeout_s: int = DEFAULT_SIDE_TIMEOUT

    def is_protected(self, path):
        folded = path.casefold()
        if any(matches_path(folded, pattern.casefold()) for pattern in PROTECTED_DEFAULTS):
            return True
        if any(matches_path(path, pattern) for pattern in self.protected_defaults + self.protected_paths):
            return True
        return (
            any(matches_path(path, f'{directory}/**') for directory in self.test_helper_dirs)
            and not is_test_module(path)
            and not any(matches_path(path, pattern) for pattern in self.test_paths)
        )


def is_test_module(path):
    return fnmatchcase(path.rsplit('/', 1)[-1], 'test_*.py')


def is_package_metadata(path):
    folded = '/'.join(segment.casefold() for segment in path.split('/'))
    return any(matches_path(folded, rule) for rule in METADATA_PATHS)


def valid_globs(globs):
    return isinstance(globs, list) and all(
        isinstance(glob, str) and all(part not in ('', '.', '..') for part in glob.split('/'))
        for glob in globs
    )


def matches_path(path, pattern):
    parts = path.split('/')
    positions = {0}
    for component in pattern.split('/'):
        if component == '**':
            # From the earliest match, ** can consume any number of remaining components.
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {
                index + 1 for index in positions
                if index < len(parts) and fnmatchcase(parts[index], component)
            }
        if not positions:
            return False
    return len(parts) in positions


def valid_ini_line(value):
    return (isinstance(value, str) and bool(value.strip()) and
            '\0' not in value and value.splitlines() == [value])


def valid_package_path(value):
    return (
        valid_ini_line(value) and '\\' not in value and not PureWindowsPath(value).drive
        and not Path(value).is_absolute() and '..' not in Path(value).parts
    )


def valid_uv_name(value):
    return isinstance(value, str) and UV_NAME.fullmatch(value) is not None


def pytest_plugins(repo, field, plugins):
    if (not isinstance(plugins, list) or
            not all(isinstance(name, str) and all(part.isidentifier() for part in name.split('.'))
                    for name in plugins) or len(set(plugins)) != len(plugins)):
        raise TargetConfigError(f'{repo}: {field} must be a list of unique Python module names')
    return tuple(plugins)


def pytest_ini_options(repo, options):
    if not isinstance(options, dict):
        raise TargetConfigError(f'{repo}: test.ini_options must be a table')
    if unknown := options.keys() - INI_KEYS:
        raise TargetConfigError(f'{repo}: unsupported test.ini_options keys: {sorted(unknown)!r}')
    result = {}
    for key, value in options.items():
        if key == 'testpaths':
            continue
        if key == 'asyncio_mode':
            if not valid_ini_line(value):
                raise TargetConfigError(f'{repo}: test.ini_options.{key} must be a single-line string')
            result[key] = value
            continue
        if isinstance(value, str):
            if key == 'pythonpath':
                try:
                    value = shlex.split(value)
                except ValueError as exc:
                    raise TargetConfigError(f'{repo}: invalid test.ini_options.{key}: {exc}') from exc
            else:
                value = [line for line in value.splitlines() if line.strip()]
        if not isinstance(value, list) or not all(valid_ini_line(item) for item in value):
            raise TargetConfigError(f'{repo}: test.ini_options.{key} must contain single-line strings')
        result[key] = tuple(value)
    return result


def pytest_packages(repo, packages):
    if not isinstance(packages, dict):
        raise TargetConfigError(f'{repo}: test.packages must be a table')
    result = {}
    for name, table in packages.items():
        field = f'test.packages.{name}'
        if not valid_package_path(name) or Path(name).name != name:
            raise TargetConfigError(f'{repo}: invalid test.packages directory name {name!r}')
        if not isinstance(table, dict):
            raise TargetConfigError(f'{repo}: {field} must be a table')
        if unknown := table.keys() - PACKAGE_KEYS:
            raise TargetConfigError(f'{repo}: unsupported {field} keys: {sorted(unknown)!r}')

        options = {}
        for key in ('testpaths', 'pythonpath', 'markers'):
            if key not in table:
                continue
            value = table[key]
            valid_item = valid_ini_line if key == 'markers' else valid_package_path
            if not isinstance(value, list) or not all(valid_item(item) for item in value):
                expected = 'single-line strings' if key == 'markers' else 'package-relative paths'
                raise TargetConfigError(f'{repo}: {field}.{key} must be a list of {expected}')
            options[key] = tuple(value)
        if 'timeout' in table:
            value = table['timeout']
            if (type(value) not in (int, float) or value < 0 or
                    (isinstance(value, float) and not math.isfinite(value))):
                raise TargetConfigError(f'{repo}: {field}.timeout must be a finite nonnegative number')
            options['timeout'] = str(value)
        if 'timeout_method' in table:
            value = table['timeout_method']
            if value not in ('thread', 'signal'):
                raise TargetConfigError(f'{repo}: {field}.timeout_method must be thread or signal')
            options['timeout_method'] = value

        deselect = table.get('deselect', [])
        if not isinstance(deselect, list) or not all(
            valid_ini_line(node) and valid_package_path(node.partition('::')[0]) for node in deselect
        ):
            raise TargetConfigError(f'{repo}: {field}.deselect must be a list of package-relative node IDs')
        plugins = pytest_plugins(repo, f'{field}.plugins', table.get('plugins', []))

        uv_package = table.get('uv_package', name)
        if not valid_uv_name(uv_package):
            raise TargetConfigError(f'{repo}: {field}.uv_package must be a project name')
        uv_project = table.get('uv_project', 'workspace')
        if uv_project not in ('workspace', 'standalone'):
            raise TargetConfigError(f'{repo}: {field}.uv_project must be workspace or standalone')
        uv_lists = {}
        for key in ('uv_extras', 'uv_groups', 'uv_with'):
            value = table.get(key, [])
            if not isinstance(value, list) or not all(valid_uv_name(item) for item in value):
                raise TargetConfigError(f'{repo}: {field}.{key} must be a list of names')
            uv_lists[key] = tuple(value)
        explicit_uv_deps = 'uv_extras' in table or 'uv_groups' in table
        result[name] = PackageSettings(
            options, tuple(deselect), plugins, uv_package=uv_package,
            uv_project=uv_project, explicit_uv_deps=explicit_uv_deps, **uv_lists,
        )
    return result


def pytest_uv(repo, table):
    if not isinstance(table, dict):
        raise TargetConfigError(f'{repo}: test.uv must be a table')
    if unknown := table.keys() - UV_KEYS:
        raise TargetConfigError(f'{repo}: unsupported test.uv keys: {sorted(unknown)!r}')
    enabled = table.get('enabled', False)
    if type(enabled) is not bool:
        raise TargetConfigError(f'{repo}: test.uv.enabled must be a boolean')
    paths = {}
    for key in ('bin', 'cache_dir', 'python'):
        if key not in table:
            if enabled:
                raise TargetConfigError(f'{repo}: test.uv.{key} is required when test.uv is enabled')
            continue
        value = table[key]
        if not valid_ini_line(value) or not Path(value).is_absolute():
            raise TargetConfigError(f'{repo}: test.uv.{key} must be an absolute path')
        paths[key] = Path(value)
    return UvSettings(**paths) if enabled else None


def workspace_packages(root):
    """Return sorted directory names under root/packages/ that declare a [project] table."""
    packages_dir = Path(root) / 'packages'
    if not packages_dir.is_dir():
        return ()
    found = []
    for entry in sorted(packages_dir.iterdir()):
        if not entry.is_dir() or entry.is_symlink():
            continue
        manifest = entry / 'pyproject.toml'
        if not manifest.is_file() or manifest.is_symlink():
            continue
        try:
            with manifest.open('rb') as stream:
                data = tomllib.load(stream)
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            raise TargetConfigError(f'{manifest}: cannot load pyproject.toml: {exc}') from exc
        if isinstance(data.get('project'), dict):
            found.append(entry.name)
    return tuple(found)


def missing_explicit_package_entries(target, workspace_root=None):
    """Report packages missing a [test.packages] table or explicit uv_extras/uv_groups."""
    packages = target.packages or {}
    missing = {}
    if workspace_root is not None:
        root = Path(workspace_root)
        if not root.is_dir():
            raise TargetConfigError(f'workspace root is not a directory: {workspace_root}')
        for name in workspace_packages(root):
            if name not in packages:
                missing[name] = f'missing [test.packages."{name}"] table'
    for name, settings in sorted(packages.items()):
        if not (settings.explicit_uv_deps or settings.uv_extras or settings.uv_groups):
            missing[name] = 'missing explicit uv_extras or uv_groups'
    return {name: missing[name] for name in sorted(missing)}


def load_target(repo):
    if not REPOSITORY.fullmatch(repo) or repo.split('/')[1] in ('.', '..'):
        raise TargetConfigError(f'invalid repository name: {repo!r}; expected OWNER/REPO')
    key = repo.lower().replace('/', '__')
    relative_config = f'repos/{key}.toml'
    config = CHECKS_ROOT / relative_config
    try:
        if config.resolve() != config:
            raise TargetConfigError(f'{repo}: trusted config must be a regular checkout file')
        with config.open('rb') as stream:
            record = tomllib.load(stream)
    except FileNotFoundError:
        raise TargetConfigError(f'{repo}: no test command; missing trusted config {relative_config}') from None
    except (OSError, RuntimeError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise TargetConfigError(f'{repo}: cannot load trusted config {relative_config}: {exc}') from exc

    if unknown := record.keys() - CONFIG_KEYS.keys():
        raise TargetConfigError(f'{repo}: unsupported config sections or keys: {sorted(unknown)!r}')
    for section, fields in CONFIG_KEYS.items():
        table = record.get(section)
        if not isinstance(table, dict):
            raise TargetConfigError(f'{repo}: missing or invalid [{section}] table in {relative_config}')
        if unknown := table.keys() - fields:
            raise TargetConfigError(f'{repo}: unsupported {section} keys: {sorted(unknown)!r}')

    try:
        test = record['test']
        protected = record['protected']
        argv = test['command']
        test_paths = test.get('paths')
        protected_paths = protected['paths']
        label = record['runner']['label']
        approvals_dir = record['approvals']['dir']
    except KeyError:
        raise TargetConfigError(f'{repo}: missing required fields in {relative_config}') from None

    if (not isinstance(argv, list) or not argv or
            not all(isinstance(arg, str) and arg for arg in argv) or
            sum(arg.count('{junit}') for arg in argv) != 1):
        raise TargetConfigError(f'{repo}: expected command argv containing one {{junit}}')
    if test_paths is not None and (not test_paths or not valid_globs(test_paths)):
        raise TargetConfigError(f'{repo}: test.paths must be a nonempty list of repository-relative globs')
    helper_dirs = test.get('helper_dirs', [])
    no_test_paths = test.get('no_test_paths', [])
    deploy = protected.get('deploy', [])
    for field, globs in (
        ('test.helper_dirs', helper_dirs), ('test.no_test_paths', no_test_paths),
        ('protected.paths', protected_paths), ('protected.deploy', deploy),
    ):
        if not valid_globs(globs):
            raise TargetConfigError(f'{repo}: {field} must be a list of repository-relative globs')
    plugins = pytest_plugins(repo, 'test.plugins', test.get('plugins', []))
    ini_options = pytest_ini_options(repo, test.get('ini_options', {}))
    packages = pytest_packages(repo, test['packages']) if 'packages' in test else None
    select = test.get('select', 'all')
    if select not in ('changed-packages', 'all'):
        raise TargetConfigError(f'{repo}: test.select must be "changed-packages" or "all"')
    if select == 'changed-packages' and (not packages or not test_paths):
        raise TargetConfigError(f'{repo}: test.select = "changed-packages" requires test.packages and test.paths')
    side_timeout_s = test.get('side_timeout_s', DEFAULT_SIDE_TIMEOUT)
    if type(side_timeout_s) is not int or not 60 <= side_timeout_s <= 14400:
        raise TargetConfigError(f'{repo}: test.side_timeout_s must be an integer in 60..14400')
    uv = pytest_uv(repo, test.get('uv', {}))
    if uv is not None and not packages:
        raise TargetConfigError(f'{repo}: test.uv requires a nonempty test.packages table')
    if not isinstance(label, str) or not label.strip():
        raise TargetConfigError(f'{repo}: runner.label must be a nonempty string')
    expected_dir = 'approvals' if repo.lower() == SANDBOX_REPO else f'approvals/{key}'
    if approvals_dir not in (expected_dir, expected_dir + '/'):
        raise TargetConfigError(f'{repo}: approvals.dir must be {expected_dir!r}')

    protected_defaults = PROTECTED_DEFAULTS + tuple(deploy)
    return Target(
        command=tuple(argv), test_paths=tuple(test_paths or ()), protected_paths=tuple(protected_paths),
        runner_label=label, approvals_dir=expected_dir, protected_defaults=protected_defaults,
        test_helper_dirs=tuple(helper_dirs), plugins=plugins, ini_options=ini_options, packages=packages,
        uv=uv, select=select, no_test_paths=tuple(no_test_paths), side_timeout_s=side_timeout_s,
    )


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print('usage: targets.py OWNER/REPO', file=sys.stderr)
        raise SystemExit(1)
    try:
        load_target(sys.argv[1])
    except TargetConfigError as exc:
        print(f'Gateway target: {exc}', file=sys.stderr)
        raise SystemExit(1)
