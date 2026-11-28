"""Load target policy from the trusted gateway-checks checkout."""
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
import re
import shlex
import sys
import tomllib


CHECKS_ROOT = Path(__file__).resolve().parents[1]
SANDBOX_REPO = 'sovereignworks/gateway-sandbox'
REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+')
PROTECTED_DEFAULTS = (
    '**/conftest.py', '**/pytest.ini', '**/tox.ini', '**/setup.cfg',
    '**/pyproject.toml', '**/*.dist-info/**', '**/*.egg-info/**',
    '.github/**', '**/CODEOWNERS',
)
CONFIG_KEYS = {
    'test': {'command', 'paths', 'helper_dirs', 'plugins', 'ini_options'},
    'protected': {'paths', 'deploy'},
    'runner': {'label'},
    'approvals': {'dir'},
}
INI_KEYS = {'asyncio_mode', 'markers', 'filterwarnings', 'pythonpath', 'testpaths'}


class TargetConfigError(ValueError):
    pass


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

    def is_protected(self, path):
        if any(matches_path(path, pattern) for pattern in self.protected_defaults + self.protected_paths):
            return True
        return (
            any(matches_path(path, f'{directory}/**') for directory in self.test_helper_dirs)
            and not is_test_module(path)
            and not any(matches_path(path, pattern) for pattern in self.test_paths)
        )


def is_test_module(path):
    return fnmatchcase(path.rsplit('/', 1)[-1], 'test_*.py')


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
    deploy = protected.get('deploy', [])
    for field, globs in (
        ('test.helper_dirs', helper_dirs), ('protected.paths', protected_paths), ('protected.deploy', deploy),
    ):
        if not valid_globs(globs):
            raise TargetConfigError(f'{repo}: {field} must be a list of repository-relative globs')
    plugins = test.get('plugins', [])
    if (not isinstance(plugins, list) or
            not all(isinstance(name, str) and all(part.isidentifier() for part in name.split('.'))
                    for name in plugins) or len(set(plugins)) != len(plugins)):
        raise TargetConfigError(f'{repo}: test.plugins must be a list of unique Python module names')
    ini_options = pytest_ini_options(repo, test.get('ini_options', {}))
    if not isinstance(label, str) or not label.strip():
        raise TargetConfigError(f'{repo}: runner.label must be a nonempty string')
    expected_dir = 'approvals' if repo.lower() == SANDBOX_REPO else f'approvals/{key}'
    if approvals_dir not in (expected_dir, expected_dir + '/'):
        raise TargetConfigError(f'{repo}: approvals.dir must be {expected_dir!r}')

    return Target(
        command=tuple(argv), test_paths=tuple(test_paths or ()), protected_paths=tuple(protected_paths),
        runner_label=label, approvals_dir=expected_dir, protected_defaults=PROTECTED_DEFAULTS + tuple(deploy),
        test_helper_dirs=tuple(helper_dirs), plugins=tuple(plugins), ini_options=ini_options,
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
