"""Load target policy from the trusted gateway-checks checkout."""
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
import re
import sys
import tomllib


CHECKS_ROOT = Path(__file__).resolve().parents[1]
SANDBOX_REPO = 'sovereignworks/gateway-sandbox'
REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+')


class TargetConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    command: tuple[str, ...]
    test_paths: tuple[str, ...]
    protected_paths: tuple[str, ...]
    runner_label: str
    approvals_dir: str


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

    try:
        argv = record['test']['command']
        test_paths = record['test'].get('paths')
        protected_paths = record['protected']['paths']
        label = record['runner']['label']
        approvals_dir = record['approvals']['dir']
    except (KeyError, TypeError):
        raise TargetConfigError(f'{repo}: missing required fields in {relative_config}') from None

    if (not isinstance(argv, list) or not argv or
            not all(isinstance(arg, str) and arg for arg in argv) or
            sum(arg.count('{junit}') for arg in argv) != 1):
        raise TargetConfigError(f'{repo}: expected command argv containing one {{junit}}')
    if test_paths is not None and (not test_paths or not valid_globs(test_paths)):
        raise TargetConfigError(f'{repo}: test.paths must be a nonempty list of repository-relative globs')
    if not valid_globs(protected_paths):
        raise TargetConfigError(f'{repo}: protected.paths must be a list of repository-relative globs')
    if not isinstance(label, str) or not label.strip():
        raise TargetConfigError(f'{repo}: runner.label must be a nonempty string')
    expected_dir = 'approvals' if repo.lower() == SANDBOX_REPO else f'approvals/{key}'
    if approvals_dir not in (expected_dir, expected_dir + '/'):
        raise TargetConfigError(f'{repo}: approvals.dir must be {expected_dir!r}')

    return Target(tuple(argv), tuple(test_paths or ()), tuple(protected_paths), label, expected_dir)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print('usage: targets.py OWNER/REPO', file=sys.stderr)
        raise SystemExit(1)
    try:
        load_target(sys.argv[1])
    except TargetConfigError as exc:
        print(f'Gateway target: {exc}', file=sys.stderr)
        raise SystemExit(1)
