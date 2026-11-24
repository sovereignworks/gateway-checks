from contextlib import redirect_stdout
import io
import unittest
from unittest.mock import patch

from .gw_revert import GitHub, Halt, handle_run, inverse_entries, result_marker


SHA = 'a' * 40
REVERT = 'b' * 40


class FakeAPI:
    def __init__(self):
        self.title = 'Sandbox change'
        self.result = 'red'
        self.branches = {}
        self.calls = []
        self.check_results = iter(())
        self.check_default = 'success'

    def marker(self, run):
        return self.result

    def merged_pr(self, sha):
        return {'number': 1, 'title': self.title, 'head': {'ref': 'change'}, 'labels': []}

    def branch_sha(self, branch):
        return self.branches.get(branch)

    def create_revert(self, sha, branch):
        self.calls.append(('commit', sha, branch))
        return REVERT

    def create_branch(self, branch, commit):
        self.branches[branch] = commit

    def pull(self, branch, title, sha):
        self.calls.append(('pull', branch, title, sha))
        return {'number': 2, 'head': {'sha': self.branches[branch]}}

    def label(self, pr):
        self.calls.append(('rollback', pr['number']))

    def rollback_check(self, pr):
        self.calls.append(('check', pr['number'], pr['head']['sha']))
        return next(self.check_results, self.check_default)

    def enqueue(self, pr):
        self.calls.append(('enqueue', pr['number']))


class KeeperTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.state = {'seen': {}, 'reverts': {}}
        self.run_data = {'id': 10, 'run_attempt': 1, 'head_sha': SHA}
        self.output = io.StringIO()

    def poll(self, **changes):
        with redirect_stdout(self.output):
            handle_run(self.api, self.state, lambda: None, {**self.run_data, **changes})

    def test_red_opens_labels_and_enqueues_once(self):
        self.api.check_results = iter((None, 'success'))
        with patch(f'{__package__}.gw_revert.time.sleep') as sleep:
            self.poll()
        sleep.assert_called_once_with(20)
        self.poll()
        self.poll(run_attempt=2)
        branch = 'revert/' + SHA[:12]
        self.assertEqual(self.api.calls, [('commit', SHA, branch),
                         ('pull', branch, 'Revert "Sandbox change"', SHA),
                         ('rollback', 2), ('check', 2, REVERT), ('check', 2, REVERT), ('enqueue', 2)])
        self.assertIn('second first-use red', self.output.getvalue())

    def test_required_run_for_revert_head_enqueues(self):
        github = GitHub(None, None)
        required_run = {
            'id': 20, 'name': 'sov-required', 'display_title': 'Revert "Sandbox change"',
            'path': '.github/workflows/sov-required.yml', 'event': 'pull_request',
            'head_sha': REVERT, 'pull_requests': [{'number': 2}],
            'created_at': '2026-11-24T13:32:00Z', 'status': 'completed', 'conclusion': 'success',
        }
        other_pr = {
            **required_run, 'id': 21, 'display_title': 'Other change',
            'head_sha': 'c' * 40, 'pull_requests': [{'number': 3}],
        }
        other_workflow = {
            **required_run, 'id': 22, 'name': 'other', 'path': '.github/workflows/other.yml',
        }
        unrelated = [other_pr, other_workflow]
        with patch.object(github, 'pages', side_effect=[unrelated, [*unrelated, required_run]]), \
                patch.object(self.api, 'rollback_check', github.rollback_check), \
                patch(f'{__package__}.gw_revert.time.sleep') as sleep:
            self.poll()
        sleep.assert_called_once_with(20)
        self.assertEqual(self.api.calls[-1], ('enqueue', 2))

    def test_failed_rollback_checks_alert_without_enqueue_or_retry(self):
        self.api.check_default = 'failure'
        self.poll()
        self.poll()
        self.assertEqual(self.api.calls[-2:], [('rollback', 2), ('check', 2, REVERT)])
        self.assertEqual(self.api.calls.count(('check', 2, REVERT)), 1)
        self.assertNotIn(('enqueue', 2), self.api.calls)
        self.assertIn('ALERT: rollback PR 2 required checks: failure', self.output.getvalue())
        self.assertIn('10:1', self.state['seen'])

    def test_rollback_checks_timeout_alerts_without_enqueue_or_retry(self):
        self.api.check_default = None
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds

        with patch(f'{__package__}.gw_revert.time.monotonic', side_effect=lambda: now), \
                patch(f'{__package__}.gw_revert.time.sleep', side_effect=advance):
            self.poll()
            self.poll()
        self.assertEqual(now, 1200)
        self.assertEqual(self.api.calls.count(('check', 2, REVERT)), 60)
        self.assertNotIn(('enqueue', 2), self.api.calls)
        self.assertIn('ALERT: rollback PR 2 required checks: timed out', self.output.getvalue())
        self.assertIn('10:1', self.state['seen'])

    def test_revert_and_unverified_failure_alert_without_writes(self):
        self.api.title = 'Revert "Sandbox change"'
        self.poll()
        self.api.result = None
        self.poll(id=11)
        self.assertEqual(self.api.calls, [])
        self.assertIn('rollback PR 1 had a red first use', self.output.getvalue())
        self.assertIn('without a verified red marker', self.output.getvalue())

    def test_retry_after_partial_write_reuses_commit_and_branch(self):
        original = self.api.enqueue

        def fail(pr):
            raise OSError('interrupted')

        self.api.enqueue = fail
        with self.assertRaises(OSError):
            self.poll()
        self.api.enqueue = original
        self.poll()
        self.assertEqual(sum(call[0] == 'commit' for call in self.api.calls), 1)
        self.assertEqual(self.api.calls[-1], ('enqueue', 2))

    def test_result_must_be_unique_and_red_names_files(self):
        line = '2026-11-24T13:31:31.0Z FIRST-USE RESULT: red ["tests/test_a.py"]'
        self.assertEqual(result_marker(line), 'red')
        self.assertIsNone(result_marker(line + '\n' + line))
        self.assertIsNone(result_marker('FIRST-USE RESULT: red []'))

    def test_inverse_preserves_unrelated_later_changes_and_holds_on_conflict(self):
        def blob(sha):
            return {'type': 'blob', 'mode': '100644', 'sha': sha}

        before = {'changed': blob('old'), 'deleted': blob('restored')}
        after = {'changed': blob('landed'), 'added': blob('added')}
        current = {**after, 'unrelated': blob('keep')}
        edits = inverse_entries(before, after, current)
        self.assertEqual({item['path']: item['sha'] for item in edits},
                         {'added': None, 'changed': 'old', 'deleted': 'restored'})
        with self.assertRaises(Halt):
            inverse_entries(before, after, {**current, 'changed': blob('conflict')})
