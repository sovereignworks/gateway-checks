"""One poll of gateway-sandbox first-use results on aule-ops."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


REPO = 'sovereignworks/gateway-sandbox'
CALLER = '.github/workflows/sov-firstuse.yml'
REQUIRED = '.github/workflows/sov-required.yml'
SHA = re.compile(r'[0-9a-f]{40}')
MARKER = re.compile(r'^(?:\d{4}-\d\d-\d\dT\S+ )?FIRST-USE RESULT: (ok|flake|red) (.+)$')


class Halt(RuntimeError):
    pass


def alert(text):
    print(f'ALERT: {text}', flush=True)


def request(path, token, data=None, raw=False):
    body = json.dumps(data).encode() if data is not None else None
    req = Request('https://api.github.com' + path, data=body, headers={
        'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json',
        'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'gateway-first-use-keeper',
    })
    req.add_unredirected_header('Authorization', f'Bearer {token}')
    with urlopen(req, timeout=45) as response:
        payload = response.read()
    return payload.decode('utf-8', errors='replace') if raw else json.loads(payload)


def installation_token(app_id, pem_key, permissions):
    import jwt

    now = int(time.time())
    app_token = jwt.encode({'iat': now - 30, 'exp': now + 540, 'iss': str(app_id)},
                           os.environ[pem_key], algorithm='RS256')
    installation = request(f'/repos/{REPO}/installation', app_token)
    return request(f'/app/installations/{installation["id"]}/access_tokens', app_token,
                   {'repositories': ['gateway-sandbox'], 'permissions': permissions})['token']


def result_marker(log):
    results = [match.groups() for line in log.splitlines() if (match := MARKER.fullmatch(line))]
    if len(results) != 1:
        return None
    status, value = results[0]
    try:
        files = json.loads(value)
    except ValueError:
        return None
    if not isinstance(files, list) or any(not isinstance(name, str) or not name for name in files):
        return None
    return status if status != 'red' or files else None


class GitHub:
    def __init__(self, checks_token, writer_token):
        self.checks_token = checks_token
        self.writer_token = writer_token

    def read(self, path, token=None, raw=False):
        return request(f'/repos/{REPO}' + path, token or self.checks_token, raw=raw)

    def write(self, path, data):
        return request(f'/repos/{REPO}' + path, self.writer_token, data)

    def pages(self, path, params, key=None, token=None):
        for page in range(1, 1001):
            payload = self.read(path + '?' + urlencode({**params, 'per_page': 100, 'page': page}), token)
            items = payload[key] if key else payload
            yield from items
            if len(items) < 100:
                return
        raise Halt('pagination limit reached')

    def runs(self, since):
        params = {'branch': 'main', 'event': 'push', 'status': 'completed', 'created': '>=' + since}
        records = {}
        # Include earlier attempts when a run was rerun before the keeper saw it.
        for run in self.pages('/actions/workflows/sov-firstuse.yml/runs', params, 'workflow_runs'):
            if (run['path'] != CALLER or run['event'] != 'push' or run['head_branch'] != 'main' or
                    run['head_repository']['full_name'] != REPO):
                continue
            for number in range(1, run['run_attempt'] + 1):
                current = run if number == run['run_attempt'] else self.read(
                    f'/actions/runs/{run["id"]}/attempts/{number}')
                if current['status'] == 'completed' and current['conclusion'] == 'failure':
                    records[(run['id'], number)] = current
        return [records[key] for key in sorted(records)]

    def marker(self, run):
        path = f'/actions/runs/{run["id"]}/attempts/{run["run_attempt"]}/jobs'
        jobs = [job for job in self.pages(path, {}, 'jobs')
                if job['name'] == 'report / first-use' and job['conclusion'] == 'failure']
        if len(jobs) != 1:
            return None
        return result_marker(self.read(f'/actions/jobs/{jobs[0]["id"]}/logs', raw=True))

    def merged_pr(self, sha):
        matches = []
        for entry in self.pages(f'/commits/{sha}/pulls', {}):
            pr = self.read(f'/pulls/{entry["number"]}')
            if (pr['merged'] and pr['merge_commit_sha'] == sha and
                    pr['base']['ref'] == 'main' and pr['base']['repo']['full_name'] == REPO):
                matches.append(pr)
        if len(matches) != 1:
            raise Halt(f'{sha} has no unique merged main PR')
        return matches[0]

    def commit(self, sha):
        return self.read(f'/git/commits/{sha}')

    def tree(self, sha):
        tree = self.read(f'/git/trees/{sha}?recursive=1')
        if tree['truncated']:
            raise Halt(f'truncated Git tree {sha}')
        return {entry['path']: entry for entry in tree['tree'] if entry['type'] != 'tree'}

    def main_sha(self):
        return self.read('/git/ref/heads/main')['object']['sha']

    def branch_sha(self, branch):
        try:
            return self.read('/git/ref/heads/' + branch, self.writer_token)['object']['sha']
        except HTTPError as error:
            if error.code != 404:
                raise
            return None

    def create_revert(self, sha, branch):
        merge = self.commit(sha)
        main = self.main_sha()
        if main != sha:
            comparison = self.read(f'/compare/{sha}...{main}')
            if comparison['merge_base_commit']['sha'] != sha:
                raise Halt(f'{sha} is outside current main history')
        if len(merge['parents']) not in (1, 2):
            raise Halt(f'{sha} has no supported mainline parent')
        before = self.tree(self.commit(merge['parents'][0]['sha'])['tree']['sha'])
        after = self.tree(merge['tree']['sha'])
        main_tree = self.commit(main)['tree']['sha']
        current = after if main == sha else self.tree(main_tree)
        edits = inverse_entries(before, after, current)
        if main == sha:
            reverted_tree = self.commit(merge['parents'][0]['sha'])['tree']['sha']
        else:
            reverted_tree = self.write('/git/trees', {'base_tree': main_tree, 'tree': edits})['sha']
        commit = self.write('/git/commits', {
            'message': f'Revert {sha}\n\nThis reverts commit {sha}.',
            'tree': reverted_tree, 'parents': [main],
        })['sha']
        return commit

    def create_branch(self, branch, commit):
        self.write('/git/refs', {'ref': 'refs/heads/' + branch, 'sha': commit})

    def pull(self, branch, title, sha):
        matches = list(self.pages('/pulls', {'head': 'sovereignworks:' + branch, 'base': 'main', 'state': 'all'},
                                  token=self.writer_token))
        body = f'Automatic first-use rollback of {sha}.'
        if matches:
            if len(matches) != 1 or matches[0]['body'] != body or matches[0]['state'] != 'open':
                raise Halt(f'unexpected existing rollback PR for {sha}')
            return matches[0]
        return self.write('/pulls', {'head': branch, 'base': 'main', 'title': title, 'body': body})

    def label(self, pr):
        self.write(f'/issues/{pr["number"]}/labels', {'labels': ['rollback']})

    def rollback_check(self, pr):
        sha = pr['head']['sha']
        params = {'event': 'pull_request', 'head_sha': sha}
        runs = [run for run in self.pages('/actions/runs', params, 'workflow_runs')
                if run['path'].split('@', 1)[0].endswith(REQUIRED)
                and run['event'] == 'pull_request' and run['head_sha'] == sha]
        if not runs:
            return None
        latest = max(runs, key=lambda run: (run['created_at'], run['id']))
        if latest['status'] == 'completed':
            return latest['conclusion']
        return None

    def enqueue(self, pr):
        # Check queue membership before retrying a request with an unknown outcome.
        query = ('query($id:ID!){node(id:$id){... on PullRequest{state mergeQueueEntry{id}}}}')
        data = self.graphql(query, {'id': pr['node_id']})['node']
        if data['state'] == 'MERGED' or data['mergeQueueEntry']:
            return
        if data['state'] != 'OPEN':
            raise Halt(f'rollback PR {pr["number"]} is closed')
        mutation = ('mutation($id:ID!,$sha:GitObjectID!){enqueuePullRequest('
                    'input:{pullRequestId:$id,expectedHeadOid:$sha}){mergeQueueEntry{id}}}')
        result = self.graphql(mutation, {'id': pr['node_id'], 'sha': pr['head']['sha']})
        if not result['enqueuePullRequest']['mergeQueueEntry']:
            raise Halt(f'rollback PR {pr["number"]} was not enqueued')

    def graphql(self, query, variables):
        response = request('/graphql', self.writer_token, {'query': query, 'variables': variables})
        if response.get('errors'):
            raise Halt(f'GraphQL rejected the request: {response["errors"]!r}')
        return response['data']


def inverse_entries(before, after, current):
    """Apply an inverse tree delta where affected paths still equal the landed versions."""
    edits = []
    for path in sorted(before.keys() | after.keys()):
        old, landed = before.get(path), after.get(path)
        if old == landed:
            continue
        if current.get(path) != landed:
            raise Halt(f'revert conflicts at {path!r}')
        entry = old if old is not None else landed
        edits.append({'path': path, 'mode': entry['mode'], 'type': entry['type'],
                      'sha': old['sha'] if old is not None else None})
    if not edits:
        raise Halt('merge has no tree changes to revert')
    changing = {entry['path'] for entry in edits}
    for path in changing:
        if any(other != path and (other.startswith(path + '/') or path.startswith(other + '/'))
               for other in current.keys() - changing):
            raise Halt(f'revert conflicts with a file/directory change at {path!r}')
    return edits


def is_rollback(pr):
    return (pr['title'].lstrip().casefold().startswith('revert ') or
            pr['head']['ref'].startswith('revert/') or
            any(label['name'].casefold() == 'rollback' for label in pr['labels']))


def wait_for_rollback_checks(api, pr):
    deadline = time.monotonic() + 20 * 60
    while time.monotonic() < deadline:
        conclusion = api.rollback_check(pr)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if conclusion is not None:
            return conclusion
        time.sleep(min(20, remaining))
    return 'timed out'


def handle_run(api, state, save, run):
    sha = run['head_sha']
    key = f'{run["id"]}:{run["run_attempt"]}'
    if key in state['seen']:
        return
    if api.marker(run) != 'red':
        alert(f'first-use failure without a verified red marker ({key})')
        state['seen'][key] = 'unverified'
        save()
        return
    if not SHA.fullmatch(sha):
        raise Halt('invalid first-use head SHA')
    record = state['reverts'].get(sha)
    if record is not None and record['run'] != key:
        alert(f'second first-use red for {sha} ({key})')
        state['seen'][key] = 'second red'
        save()
        return
    if record is None:
        pr = api.merged_pr(sha)
        if is_rollback(pr):
            alert(f'rollback PR {pr["number"]} had a red first use at {sha}')
            state['seen'][key] = 'rollback red'
            save()
            return
        record = {'run': key, 'title': f'Revert "{pr["title"]}"'}
        state['reverts'][sha] = record
        save()
    branch = 'revert/' + sha[:12]
    if 'commit' not in record:
        if api.branch_sha(branch) is not None:
            raise Halt(f'branch {branch} already exists')
        record['commit'] = api.create_revert(sha, branch)
        save()
    branch_commit = api.branch_sha(branch)
    if branch_commit is None:
        api.create_branch(branch, record['commit'])
    elif branch_commit != record['commit']:
        raise Halt(f'branch {branch} moved')
    pr = api.pull(branch, record['title'], sha)
    if pr['head']['sha'] != record['commit']:
        raise Halt(f'rollback PR {pr["number"]} has an unexpected head')
    if not any(label['name'] == 'rollback' for label in pr.get('labels', [])):
        api.label(pr)
    conclusion = wait_for_rollback_checks(api, pr)
    if conclusion != 'success':
        state['seen'][key] = f'rollback checks {conclusion} #{pr["number"]}'
        save()
        alert(f'rollback PR {pr["number"]} required checks: {conclusion} ({sha})')
        return
    api.enqueue(pr)
    state['seen'][key] = f'enqueued #{pr["number"]}'
    save()
    print(f'enqueued rollback PR {pr["number"]} for {sha}', flush=True)


@contextmanager
def locked_state(path):
    with path.with_suffix(path.suffix + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            state = {'seen': {}, 'reverts': {}}

        def save():
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    json.dump(state, stream, sort_keys=True)
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(temporary, path)
                    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                finally:
                    temporary.unlink(missing_ok=True)

        yield state, save


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--since', required=True, help='UTC ISO 8601 start of the keeper rollout')
    args = parser.parse_args()
    since = datetime.fromisoformat(args.since.replace('Z', '+00:00'))
    if since.tzinfo is None:
        parser.error('--since requires a timezone')
    since = since.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    try:
        checks = installation_token(5870445, 'CHECKS_PEM', {'actions': 'read', 'contents': 'read', 'pull_requests': 'read'})
        writer = installation_token(5870442, 'WRITER_PEM', {'contents': 'write', 'pull_requests': 'write', 'issues': 'write'})
        api = GitHub(checks, writer)
        with locked_state(args.state) as (state, save):
            for run in api.runs(since):
                handle_run(api, state, save, run)
    except (Halt, OSError, KeyError, ValueError) as exc:
        alert(str(exc))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
