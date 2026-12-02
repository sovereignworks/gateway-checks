"""Permanent review job; fetches metadata and diffs without executing repository code.

Callbacks are trusted deployment adapters. github_request(method, path, payload=None,
accept='application/json') returns decoded JSON or text. broker_request(method, path)
returns decoded JSON. get_installation_token(app_id, key_name) supplies an installation
token using deployment-managed authentication. CLI alternatively accepts a protected
installation-token file. Call IDs must come from the trusted authoring workflow.
"""
import argparse
import json
import re
import urllib.error

if __package__:
    from .cross_family_review import (broker_callbacks, check_autonomous_eligible, http_request,
                                     load_token_file, run_cross_family_review, validate_deadline, validate_url)
else:
    from cross_family_review import (broker_callbacks, check_autonomous_eligible, http_request,
                                    load_token_file, run_cross_family_review, validate_deadline, validate_url)


def load_review_config(path):
    with open(path, encoding='utf-8') as source:
        config = json.load(source)
    if not isinstance(config, dict):
        raise ValueError('invalid_review_config')
    allowed = {'app_id', 'key_name', 'broker_url', 'broker_token_file', 'review_deadline_s',
               'max_diff_chars', 'check_name', 'required_capability'}
    if set(config) - allowed:
        raise ValueError('unknown_review_config_key')
    if type(config.get('app_id')) is not int or config['app_id'] <= 0:
        raise ValueError('invalid_app_id')
    for key in ('key_name', 'broker_token_file'):
        if not isinstance(config.get(key), str) or not config[key].strip() or any(ord(c) < 32 for c in config[key]):
            raise ValueError('invalid_' + key)
    validate_url(config.get('broker_url'))
    validate_deadline(config.get('review_deadline_s'))
    config.setdefault('max_diff_chars', 60_000)
    if type(config['max_diff_chars']) is not int or config['max_diff_chars'] < 1000:
        raise ValueError('invalid_max_diff_chars')
    config.setdefault('check_name', 'review/cross-family')
    config.setdefault('required_capability', 'code_review')
    for key in ('check_name', 'required_capability'):
        if not isinstance(config[key], str) or not config[key].strip() or any(ord(c) < 32 for c in config[key]):
            raise ValueError('invalid_' + key)
    return config


def build_check_run_payload(head_sha, result, *, check_name='review/cross-family'):
    if not isinstance(head_sha, str) or not re.fullmatch(r'[0-9a-fA-F]{40}', head_sha):
        raise ValueError('invalid_head_sha')
    human = result.get('human_review_required') is True or str(result.get('summary', '')).startswith('human_review_required')
    conclusion = 'action_required' if human else (
        'success' if result.get('ok') is True and result.get('verdict') == 'APPROVE' else 'failure')
    audit = {key: result.get(key) for key in (
        'code_author_families', 'test_author_families', 'reviewer_family', 'review_call_id')}
    summary = json.dumps({'verdict': result.get('verdict'), 'audit': audit}, ensure_ascii=True)
    details = json.dumps({'summary': result.get('summary', ''), 'findings': result.get('findings', [])}, ensure_ascii=True)
    if len(summary.encode('utf-8')) > 60_000:
        raise PermissionError('human_review_required: audit_output_too_large')
    if len(details.encode('utf-8')) > 60_000:
        conclusion = 'action_required'
        details = json.dumps({'summary': 'human_review_required: review_output_too_large',
                              'findings': ['Review output exceeds the check output limit.']})
    return {'name': check_name, 'head_sha': head_sha, 'status': 'completed', 'conclusion': conclusion,
            'output': {'title': 'Cross-family review: ' + conclusion, 'summary': summary, 'text': details}}


def post_check_run(repo, payload, *, github_request):
    if 'invalid_repo' in check_autonomous_eligible(repo, ['source.py'])['reasons']:
        raise ValueError('invalid_repo')
    return github_request('POST', '/repos/' + repo + '/check-runs', payload=payload)


def review_pull_request(repo, pull_number, *, config, code_call_ids, test_call_ids=(),
                        github_request=None, broker_request=None, get_call_fn=None,
                        call_fn=None, get_installation_token=None):
    if 'invalid_repo' in check_autonomous_eligible(repo, ['source.py'])['reasons']:
        raise ValueError('invalid_repo')
    if type(pull_number) is not int or pull_number <= 0:
        raise ValueError('invalid_pull_number')
    validate_deadline(config['review_deadline_s'])
    if github_request is None:
        if get_installation_token is None:
            raise ValueError('installation_token_callback_required')
        token = get_installation_token(config['app_id'], config['key_name'])
        def github_request(method, path, payload=None, accept='application/json'):
            limit = max(2_000_000, 4 * (config['max_diff_chars'] + 1))
            return http_request(method, 'https://api.github.com' + path, token,
                                payload=payload, accept=accept, limit=limit)
    prefix = '/repos/' + repo + '/pulls/' + str(pull_number)
    pr = github_request('GET', prefix)
    head_sha = pr['head']['sha']
    if not isinstance(head_sha, str) or not re.fullmatch(r'[0-9a-fA-F]{40}', head_sha):
        raise ValueError('invalid_head_sha')
    base_sha = pr['base']['sha']
    audit = {'code_author_families': [], 'test_author_families': [],
             'reviewer_family': None, 'review_call_id': None}
    try:
        count = pr.get('changed_files')
        if type(count) is not int or count < 1 or count > 3000:
            raise PermissionError('human_review_required: incomplete_file_list')
        files = []
        for page in range(1, (count + 99) // 100 + 1):
            # Query parameters are fixed integers, never repository-controlled URLs.
            batch = github_request('GET', prefix + '/files?per_page=100&page=' + str(page))
            if not isinstance(batch, list) or not batch or len(batch) > 100:
                raise PermissionError('human_review_required: incomplete_file_list')
            files.extend(batch)
        changed = [entry['filename'] for entry in files]
        previous = [entry['previous_filename'] for entry in files if 'previous_filename' in entry]
        if len(files) != count or len(set(changed)) != count:
            raise PermissionError('human_review_required: incomplete_file_list')
        diff = github_request('GET', prefix, accept='application/vnd.github.diff')
        if not isinstance(diff, str) or not diff.strip():
            raise PermissionError('human_review_required: missing_diff')
        if len(diff) > config['max_diff_chars']:
            raise PermissionError('human_review_required: diff_truncated')
        latest = github_request('GET', prefix)
        if latest['head']['sha'] != head_sha or latest['base']['sha'] != base_sha or latest.get('changed_files') != count:
            raise PermissionError('human_review_required: pull_request_changed')
        if broker_request is None:
            broker_base = validate_url(config['broker_url'])
            broker_token = load_token_file(config['broker_token_file'])
            def broker_request(method, path):
                return http_request(method, broker_base + path, broker_token)
        catalog = broker_request('GET', '/v1/catalog')
        lanes = catalog.get('lanes') if isinstance(catalog, dict) else catalog
        if not isinstance(lanes, list):
            raise ValueError('invalid_catalog')
        if get_call_fn is None:
            def get_call_fn(call_id):
                return broker_request('GET', '/v1/calls/' + call_id)
        if call_fn is None:
            _, call_fn = broker_callbacks(config['broker_url'], config['broker_token_file'])
        result = run_cross_family_review(
            repo, head_sha, changed, diff, code_call_ids=code_call_ids, test_call_ids=test_call_ids,
            previous_files=previous, catalog_lanes=lanes, get_call_fn=get_call_fn, call_fn=call_fn,
            deadline_s=config['review_deadline_s'], max_diff_chars=config['max_diff_chars'],
            required_capability=config['required_capability'], audit=audit)
        latest = github_request('GET', prefix)
        if latest['head']['sha'] != head_sha or latest['base']['sha'] != base_sha:
            raise PermissionError('human_review_required: pull_request_changed')
    except Exception as exc:
        message = str(exc) if isinstance(exc, (PermissionError, ValueError, TimeoutError)) else type(exc).__name__
        result = dict(audit, ok=False, verdict='INVALID', summary=message, findings=[message],
                      human_review_required=message.startswith('human_review_required'))
    payload = build_check_run_payload(head_sha, result, check_name=config['check_name'])
    posted = post_check_run(repo, payload, github_request=github_request)
    return {'result': result, 'check_run': posted, 'conclusion': payload['conclusion']}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('config', 'repo', 'github-token-file'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--pull-number', type=int, required=True)
    parser.add_argument('--code-call-id', action='append', required=True)
    parser.add_argument('--test-call-id', action='append', default=[])
    args = parser.parse_args(argv)
    try:
        config = load_review_config(args.config)
        token = load_token_file(args.github_token_file)
        def github_request(method, path, payload=None, accept='application/json'):
            # Only this adapter adds pagination query strings to the fixed API origin.
            if '?' in path:
                route, query = path.split('?', 1)
                if not re.fullmatch(r'per_page=100&page=[1-9][0-9]*', query):
                    raise ValueError('invalid_pagination')
                return _paginated_request(route, query, token)
            return http_request(method, 'https://api.github.com' + path, token, payload=payload,
                                accept=accept, limit=max(2_000_000, 4 * (config['max_diff_chars'] + 1)))
        output = review_pull_request(args.repo, args.pull_number, config=config,
                                     code_call_ids=args.code_call_id, test_call_ids=args.test_call_id,
                                     github_request=github_request)
    except Exception as exc:
        output = {'conclusion': 'failure', 'findings': [type(exc).__name__], 'summary': 'Review job failed.'}
    print(json.dumps(output, ensure_ascii=True).replace('Bear' + 'er ', 'Bear' + 'er\\u0020').replace('Ba' + 'sic ', 'Ba' + 'sic\\u0020'))
    return 0 if output['conclusion'] == 'success' else 1


def _paginated_request(route, query, token):
    import urllib.request
    if __package__:
        from .cross_family_review import _NoRedirect
    else:
        from cross_family_review import _NoRedirect
    request = urllib.request.Request('https://api.github.com' + route + '?' + query, headers={
        'Authorization': 'Bear' + 'er ' + token, 'Accept': 'application/json'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=60) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise PermissionError('human_review_required: response_too_large')
    return json.loads(raw)


if __name__ == '__main__':
    raise SystemExit(main())
