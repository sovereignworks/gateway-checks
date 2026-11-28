import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import URLError
from urllib.request import Request, urlopen

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from checks.patch_id import patch_id
from checks.targets import CHECKS_ROOT, SANDBOX_REPO, TargetConfigError, load_target, matches_path


REPO = SANDBOX_REPO
WRITER = 'sov-writer[bot]'
SHA = re.compile(r'[0-9a-f]{40}')
QUEUE_REF = re.compile(r'refs/heads/gh-readonly-queue/main/pr-([1-9][0-9]*)-[0-9a-f]{40}')


def is_test_path(path):
    return path.startswith('tests/') or re.search(r'(^|/)test_[^/]*\.py$', path) is not None


def approval_matches(path, expected):
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return isinstance(record, dict) and record.get('patch_id') == expected


def repo_approval_matches(config, expected):
    path = CHECKS_ROOT / config.approvals_dir / f'{expected[:16]}.json'
    return path.resolve() == path and approval_matches(path, expected)


def in_checkout(target, base, head):
    previous = Path.cwd()
    try:
        os.chdir(target)
        return patch_id(base, head)
    finally:
        os.chdir(previous)


def git(*args):
    return subprocess.check_output(['git', *args], timeout=300)


def rollback_identity(pr, repo):
    return (pr.get('base', {}).get('ref') == 'main' and
            (pr.get('base', {}).get('repo') or {}).get('full_name') == repo and
            (pr.get('user') or {}).get('login') == WRITER and
            (pr.get('user') or {}).get('type') == 'Bot' and
            any(label.get('name') == 'rollback' for label in pr.get('labels', [])))


def inverse_patch_ids():
    history = git('rev-list', '--first-parent', '--parents', 'refs/remotes/origin/main')
    for line in history.decode('ascii').splitlines():
        commit, *parents = line.split()
        if not parents or git('rev-parse', f'{commit}^{{tree}}') == git('rev-parse', f'{parents[0]}^{{tree}}'):
            continue
        yield patch_id(commit, parents[0])


def rollback_approved(pr, expected, reverse_ids, repo=REPO):
    return rollback_identity(pr, repo) and sum(pid == expected for pid in reverse_ids()) == 1


def queue_pull(number, token, repo):
    request = Request(f'https://api.github.com/repos/{repo}/pulls/{number}', headers={
        'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'gateway-checks',
    })
    if token:
        request.add_unredirected_header('Authorization', f'Bearer {token}')
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def pull_for_patch(event_name, event, base, head, expected, token, repo=REPO):
    if event_name == 'pull_request':
        pr = event.get('pull_request', {})
        return pr if pr.get('base', {}).get('sha') == base and pr.get('head', {}).get('sha') == head else {}
    if event_name != 'merge_group':
        return {}
    group = event.get('merge_group', {})
    match = QUEUE_REF.fullmatch(group.get('head_ref', ''))
    if (not match or group.get('base_ref') != 'refs/heads/main' or
            group.get('base_sha') != base or group.get('head_sha') != head or
            git('rev-parse', f'{head}^1').strip().decode('ascii') != base):
        return {}
    number = int(match[1])
    # Public repositories can expose pull metadata without elevating the job token.
    try:
        pr = queue_pull(number, None, repo)
    except URLError:
        if not token:
            raise
        pr = queue_pull(number, token, repo)
    if pr.get('number') != number or pr.get('state') != 'open' or not rollback_identity(pr, repo):
        return {}
    pr_head = pr.get('head', {}).get('sha', '')
    if not SHA.fullmatch(pr_head) or (pr.get('head', {}).get('repo') or {}).get('full_name') != repo:
        return {}
    auth = base64.b64encode(f'x-access-token:{token}'.encode()).decode() if token else ''
    fetch = ['-c', f'http.extraheader=AUTHORIZATION: basic {auth}'] if token else []
    git(*fetch, 'fetch', '--no-tags', f'https://github.com/{repo}', f'refs/pull/{number}/head')
    if git('rev-parse', 'FETCH_HEAD').strip().decode('ascii') != pr_head:
        return {}
    fork = git('merge-base', base, pr_head).strip().decode('ascii')
    return pr if patch_id(fork, pr_head) == expected else {}


def main(target, base, head):
    repo = os.environ.get('GITHUB_REPOSITORY', '')
    try:
        config = load_target(repo)
    except TargetConfigError as exc:
        print(f'analyse failed: {exc}', file=sys.stderr)
        return 1

    os.chdir(target)
    paths = git('diff', '--name-only', '-z', '--no-renames', base, head, '--')
    changed = [os.fsdecode(path) for path in paths.split(b'\0') if path]
    if not changed:
        print('No changed paths')
        return 0
    expected = patch_id(base, head)
    tests = []
    protected = []
    for path in changed:
        if is_test_path(path) or any(matches_path(path, pattern) for pattern in config.test_paths):
            tests.append(path)
            print(f'Changed test file: {path!r}')
        if any(matches_path(path, pattern) for pattern in config.protected_paths):
            protected.append(path)
            print(f'Changed protected file: {path!r}')
    if not tests and not protected:
        return 0

    approved = repo_approval_matches(config, expected)
    if not approved and os.environ.get('GITHUB_EVENT_PATH'):
        try:
            event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text(encoding='utf-8'))
            pr = pull_for_patch(os.environ.get('GITHUB_EVENT_NAME'), event, base, head, expected,
                                os.environ.pop('GH_TOKEN', None), repo)
            approved = rollback_approved(pr, expected, inverse_patch_ids, repo)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            # Avoid logging commands that contain the workflow token.
            print(f'Rollback verification unavailable ({type(exc).__name__})', file=sys.stderr)
    if not approved:
        kind = 'protected edit' if protected else 'test edit'
        print(f'{kind} needs approval for patch {expected}', file=sys.stderr)
        return 1
    if output := os.environ.get('GITHUB_OUTPUT'):
        with Path(output).open('a', encoding='utf-8') as stream:
            print(f'approved_patch={expected}', file=stream)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main(*sys.argv[1:]))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'analyse failed: {exc}', file=sys.stderr)
        raise SystemExit(2)
