"""Sovworks review job tests using synthetic families."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sovworks_review_job as job

SHA = "a" * 40
BASE_SHA = "b" * 40


def lane(key, family, enabled=True, caps=("code_review",)):
    return {"key": key, "family": family, "enabled": enabled,
            "capabilities": list(caps), "client": "cli-" + family,
            "service": "svc-" + family, "model": "unit-" + family}


def catalog():
    return [lane("lane-off", "fam-delta", False),
            lane("lane-author", "fam-alpha"),
            lane("lane-test", "fam-beta"),
            lane("lane-alt", "fam-delta", True, ("summarize",)),
            lane("lane-gamma", "fam-gamma")]


def records(verdict="APPROVE"):
    summary = "clean" if verdict == "APPROVE" else "fix needed"
    return {"code-1": {"state": "done", "family": "fam-alpha"},
            "test-1": {"state": "done", "lane": {"family": "fam-beta"}},
            "review-1": {"state": "done", "family": "fam-gamma",
                         "result": {"verdict": verdict, "findings": [],
                                    "summary": summary}}}


def get_from(recs):
    return lambda call_id: recs[call_id]


class Reviewer:
    def __init__(self):
        self.calls = []

    def __call__(self, lane_arg, prompt, deadline_s):
        self.calls.append((lane_arg, prompt, deadline_s))
        return {"call_id": "review-1"}


def job_config():
    return {"app_id": 70001, "key_name": "unit-key",
            "broker_url": "https://broker.example.invalid",
            "broker_token_file": "/tmp/unit-token", "review_deadline_s": 600,
            "max_diff_chars": 1000, "check_name": "review/cross-family",
            "required_capability": "code_review"}


class FakeHub:
    def __init__(self, files, diff="small diff"):
        self.files = files
        self.diff = diff
        self.posted = None
        self.posts = []
        self.requests = []

    def __call__(self, method, path, payload=None, accept="application/json"):
        self.requests.append((method, path))
        if method == "POST":
            self.posts.append((method, path, payload))
            self.posted = payload
            return {"id": 7}
        if accept != "application/json":
            return self.diff
        if path.endswith("/files?per_page=100&page=1"):
            return self.files
        return {"head": {"sha": SHA}, "base": {"sha": BASE_SHA},
                "changed_files": len(self.files)}


class FakeBroker:
    def __call__(self, method, path):
        return {"lanes": catalog()}


class JobConfigTests(unittest.TestCase):
    def write_config(self, folder, cfg):
        path = os.path.join(folder, "config.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(cfg, handle)
        return path

    def test_config_defaults_and_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = job_config()
            del cfg["max_diff_chars"], cfg["check_name"], cfg["required_capability"]
            loaded = job.load_review_config(self.write_config(folder, cfg))
            self.assertEqual(loaded["app_id"], 70001)
            self.assertEqual(loaded["key_name"], "unit-key")
            self.assertEqual(loaded["max_diff_chars"], 60000)
            self.assertEqual(loaded["review_deadline_s"], 600)
            for change in ({"app_id": 0}, {"app_id": "70001"},
                           {"key_name": " "}, {"review_deadline_s": 599},
                           {"extra": 1}):
                bad = job_config()
                bad.update(change)
                with self.subTest(change=change):
                    with self.assertRaises(ValueError):
                        job.load_review_config(self.write_config(folder, bad))
            self.assertEqual(job_config()["app_id"], 70001)

    def test_config_missing_and_invalid_types(self):
        with tempfile.TemporaryDirectory() as folder:
            for missing in ("app_id", "key_name", "broker_url",
                            "broker_token_file", "review_deadline_s"):
                bad = job_config()
                del bad[missing]
                with self.subTest(missing=missing):
                    with self.assertRaises(ValueError):
                        job.load_review_config(self.write_config(folder, bad))
            self.assertEqual(len(job_config()), 8)
            for change in ({"app_id": True}, {"key_name": "unit\x01key"},
                           {"key_name": "unit\x1fkey"},
                           {"broker_token_file": "bad\x02token"},
                           {"review_deadline_s": True},
                           {"review_deadline_s": float("nan")},
                           {"review_deadline_s": float("inf")}):
                bad = job_config()
                bad.update(change)
                with self.subTest(change=repr(change)):
                    with self.assertRaises(ValueError):
                        job.load_review_config(self.write_config(folder, bad))
            self.assertIs(job_config()["app_id"] == 70001, True)

    def test_check_payload_conclusions(self):
        approve = {"ok": True, "verdict": "APPROVE", "summary": "clean", "findings": []}
        payload = job.build_check_run_payload(SHA, approve)
        self.assertEqual(payload["conclusion"], "success")
        self.assertEqual(payload["head_sha"], SHA)
        self.assertEqual(payload["status"], "completed")
        human = dict(approve, human_review_required=True)
        self.assertEqual(job.build_check_run_payload(SHA, human)["conclusion"],
                         "action_required")
        changes = {"ok": False, "verdict": "REQUEST_CHANGES", "summary": "fix", "findings": []}
        self.assertEqual(job.build_check_run_payload(SHA, changes)["conclusion"], "failure")


class JobFlowTests(unittest.TestCase):
    def run_job(self, hub, recs, reviewer, broker=None, **over):
        kwargs = dict(config=job_config(), code_call_ids=["code-1"],
                      test_call_ids=["test-1"], github_request=hub,
                      broker_request=broker or FakeBroker(),
                      get_call_fn=get_from(recs), call_fn=reviewer)
        kwargs.update(over)
        return job.review_pull_request("sovereignworks/sov-agent", 7, **kwargs)

    def test_end_to_end_success_records_audit(self):
        recs, reviewer = records(), Reviewer()
        hub = FakeHub([{"filename": "tests/test_app.py"}])
        out = self.run_job(hub, recs, reviewer, test_call_ids=["test-1"])
        self.assertEqual(out["conclusion"], "success")
        self.assertEqual(len(hub.posts), 1)
        self.assertEqual(hub.posts[0][0], "POST")
        self.assertEqual(hub.posts[0][1], "/repos/sovereignworks/sov-agent/check-runs")
        self.assertEqual(hub.posted["head_sha"], SHA)
        self.assertEqual(hub.posted["status"], "completed")
        self.assertEqual(hub.posted["conclusion"], "success")
        result = out["result"]
        self.assertEqual(result["code_author_families"], ["fam-alpha"])
        self.assertEqual(result["test_author_families"], ["fam-beta"])
        self.assertEqual(result["reviewer_family"], "fam-gamma")
        self.assertEqual(result["review_call_id"], "review-1")
        summary = json.loads(hub.posted["output"]["summary"])
        self.assertEqual(summary["audit"]["reviewer_family"], "fam-gamma")
        self.assertEqual(len(reviewer.calls), 1)

    def test_truncated_and_renamed_excluded_need_action(self):
        recs, reviewer = records(), Reviewer()
        hub = FakeHub([{"filename": "src/app.py"}], diff="x" * 1001)
        out = self.run_job(hub, recs, reviewer)
        self.assertEqual(out["conclusion"], "action_required")
        self.assertIs(out["result"]["human_review_required"], True)
        self.assertEqual(len(hub.posts), 1)
        self.assertEqual(hub.posts[0][0], "POST")
        self.assertEqual(hub.posts[0][1], "/repos/sovereignworks/sov-agent/check-runs")
        self.assertEqual(hub.posted["head_sha"], SHA)
        self.assertEqual(hub.posted["status"], "completed")
        self.assertEqual(hub.posted["conclusion"], "action_required")
        self.assertEqual(reviewer.calls, [])
        recs, reviewer = records(), Reviewer()
        hub = FakeHub([{"filename": "src/app.py", "previous_filename": "rules/old.md"}])
        out = self.run_job(hub, recs, reviewer)
        self.assertEqual(out["conclusion"], "action_required")
        self.assertIs(out["result"]["human_review_required"], True)
        self.assertEqual(len(hub.posts), 1)
        self.assertEqual(hub.posts[0][1], "/repos/sovereignworks/sov-agent/check-runs")
        self.assertEqual(hub.posted["head_sha"], SHA)
        self.assertEqual(hub.posted["conclusion"], "action_required")
        self.assertEqual(reviewer.calls, [])

    def test_request_changes_and_unproven_are_failures(self):
        recs, reviewer = records("REQUEST_CHANGES"), Reviewer()
        hub = FakeHub([{"filename": "src/app.py"}])
        out = self.run_job(hub, recs, reviewer)
        self.assertEqual(out["conclusion"], "failure")
        self.assertEqual(len(hub.posts), 1)
        self.assertEqual(hub.posts[0][0], "POST")
        self.assertEqual(hub.posts[0][1], "/repos/sovereignworks/sov-agent/check-runs")
        self.assertEqual(hub.posted["head_sha"], SHA)
        self.assertEqual(hub.posted["status"], "completed")
        self.assertEqual(hub.posted["conclusion"], "failure")
        recs, reviewer = records(), Reviewer()
        recs["code-1"] = {"state": "running", "family": "fam-alpha"}
        hub = FakeHub([{"filename": "src/app.py"}])
        out = self.run_job(hub, recs, reviewer)
        self.assertEqual(out["conclusion"], "failure")
        self.assertEqual(len(hub.posts), 1)
        self.assertEqual(hub.posts[0][1], "/repos/sovereignworks/sov-agent/check-runs")
        self.assertEqual(hub.posted["head_sha"], SHA)
        self.assertEqual(hub.posted["conclusion"], "failure")
        self.assertEqual(reviewer.calls, [])

    def test_unknown_transport_error_is_sanitized(self):
        def bad_broker(method, path):
            raise RuntimeError("Bear" + "er unit-secret")
        recs, reviewer = records(), Reviewer()
        hub = FakeHub([{"filename": "src/app.py"}])
        out = self.run_job(hub, recs, reviewer, broker=bad_broker)
        self.assertEqual(out["conclusion"], "failure")
        self.assertEqual(out["result"]["summary"], "RuntimeError")
        self.assertNotIn("unit-secret", json.dumps(hub.posted))
        self.assertEqual(len(hub.posts), 1)
        self.assertEqual(hub.posts[0][0], "POST")
        self.assertEqual(hub.posts[0][1], "/repos/sovereignworks/sov-agent/check-runs")
        self.assertEqual(hub.posted["head_sha"], SHA)
        self.assertEqual(hub.posted["status"], "completed")
        self.assertEqual(hub.posted["conclusion"], "failure")


if __name__ == "__main__":
    unittest.main()
