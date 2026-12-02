"""Cross-family review tests using synthetic families."""
import os
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cross_family_review as cfr

SHA = "a" * 40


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


def run_kwargs(recs, reviewer):
    return dict(repo="owner/project", head_sha=SHA,
                changed_files=["src/app.py"], diff_text="small diff",
                code_call_ids=["code-1"], test_call_ids=["test-1"],
                catalog_lanes=catalog(), get_call_fn=get_from(recs),
                call_fn=reviewer, deadline_s=600, max_diff_chars=1000)


class FakeResponse:
    def __init__(self, data=b'{"ok": true}'):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=-1):
        return self.data


class FakeOpener:
    def __init__(self, response=None):
        self.request = None
        self.response = response if response is not None else FakeResponse()

    def open(self, request, timeout=0):
        self.request = request
        return self.response


class CatalogTests(unittest.TestCase):
    def test_capability_enabled_and_independence(self):
        lanes = catalog()
        keys = [entry["key"] for entry in lanes]
        beta = [entry for entry in lanes if entry["family"] == "fam-beta"][0]
        self.assertIs(beta["enabled"], True)
        self.assertIn("code_review", beta["capabilities"])
        self.assertLess(keys.index("lane-test"), keys.index("lane-gamma"))
        chosen = cfr.select_reviewer_lane({"fam-alpha"}, lanes)
        self.assertEqual(chosen["family"], "fam-beta")
        self.assertEqual(chosen["key"], "lane-test")

    def test_both_author_families_are_skipped(self):
        chosen = cfr.select_reviewer_lane({"fam-alpha", "fam-beta"}, catalog())
        self.assertEqual(chosen["family"], "fam-gamma")
        self.assertEqual(chosen["key"], "lane-gamma")
        self.assertNotIn(chosen["family"], ("fam-alpha", "fam-beta"))

    def test_fail_closed_when_no_independent_lane(self):
        lanes = [lane("lane-off", "fam-beta", False),
                 lane("lane-author", "fam-alpha"),
                 lane("lane-alt", "fam-gamma", True, ("summarize",))]
        with self.assertRaises(PermissionError) as ctx:
            cfr.select_reviewer_lane({"fam-alpha"}, lanes)
        self.assertEqual(str(ctx.exception), "no_independent_reviewer_family")
        with self.assertRaises(ValueError):
            cfr.select_reviewer_lane(set(), catalog())
        self.assertEqual(catalog()[2]["family"], "fam-beta")


class ProvenFamilyTests(unittest.TestCase):
    def test_direct_nested_and_lane_key(self):
        recs = records()
        self.assertEqual(cfr.resolve_proven_families(
            ["code-1"], get_call_fn=get_from(recs)), {"fam-alpha"})
        self.assertEqual(cfr.resolve_proven_families(
            ["test-1"], get_call_fn=get_from(recs)), {"fam-beta"})
        by_key = {"x": {"state": "done", "lane_key": "lane-gamma"}}
        self.assertEqual(cfr.resolve_proven_families(
            ["x"], get_call_fn=get_from(by_key), catalog_lanes=catalog()),
            {"fam-gamma"})

    def test_unfinished_missing_and_unknown_fail_closed(self):
        def missing(call_id):
            raise KeyError(call_id)
        bad = [lambda _: {"state": "running", "family": "fam-alpha"},
               lambda _: {"state": "done"}, lambda _: None, missing,
               lambda _: {"state": "done", "family": " "}]
        for get_call in bad:
            with self.subTest(get_call=get_call):
                with self.assertRaises(PermissionError) as ctx:
                    cfr.resolve_proven_families(["code-1"], get_call_fn=get_call)
                self.assertEqual(str(ctx.exception), "unproven_author_family")
        self.assertEqual(len(bad), 5)

    def test_conflicting_unknown_and_ambiguous_lane_key(self):
        conflicting = lambda _: {"state": "done", "family": "fam-alpha",
                                 "lane": {"family": "fam-beta"}}
        with self.assertRaises(PermissionError) as ctx:
            cfr.resolve_proven_families(["code-1"], get_call_fn=conflicting)
        self.assertEqual(str(ctx.exception), "unproven_author_family")
        unknown = lambda _: {"state": "done", "lane_key": "lane-missing"}
        with self.assertRaises(PermissionError) as ctx:
            cfr.resolve_proven_families(["x"], get_call_fn=unknown,
                                        catalog_lanes=catalog())
        self.assertEqual(str(ctx.exception), "unproven_author_family")
        dup = [lane("dup", "fam-alpha"), lane("dup", "fam-gamma")]
        by_dup = lambda _: {"state": "done", "lane_key": "dup"}
        with self.assertRaises(PermissionError) as ctx:
            cfr.resolve_proven_families(["x"], get_call_fn=by_dup, catalog_lanes=dup)
        self.assertEqual(str(ctx.exception), "unproven_author_family")
        empty = lambda _: {"state": "done", "lane_key": ""}
        with self.assertRaises(PermissionError) as ctx:
            cfr.resolve_proven_families(["x"], get_call_fn=empty, catalog_lanes=dup)
        self.assertEqual(str(ctx.exception), "unproven_author_family")

    def test_test_call_ids_required_and_recorded(self):
        recs, reviewer = records(), Reviewer()
        kwargs = run_kwargs(recs, reviewer)
        kwargs["changed_files"] = ["tests/test_app.py"]
        kwargs.pop("test_call_ids")
        with self.assertRaises(ValueError) as ctx:
            cfr.run_cross_family_review(**kwargs)
        self.assertEqual(str(ctx.exception), "test_call_ids_required")
        self.assertEqual(reviewer.calls, [])
        kwargs["test_call_ids"] = ["test-1"]
        result = cfr.run_cross_family_review(**kwargs)
        self.assertTrue(result["ok"])
        self.assertEqual(result["test_author_families"], ["fam-beta"])


class ReviewFlowTests(unittest.TestCase):
    def test_success_records_audit_and_skips_both_authors(self):
        recs, reviewer = records(), Reviewer()
        result = cfr.run_cross_family_review(**run_kwargs(recs, reviewer))
        self.assertTrue(result["ok"])
        self.assertEqual(result["verdict"], "APPROVE")
        self.assertEqual(result["code_author_families"], ["fam-alpha"])
        self.assertEqual(result["test_author_families"], ["fam-beta"])
        self.assertEqual(result["reviewer_family"], "fam-gamma")
        self.assertEqual(result["review_call_id"], "review-1")
        self.assertEqual(reviewer.calls[0][0]["family"], "fam-gamma")
        self.assertEqual(reviewer.calls[0][2], 600)

    def test_reviewer_provenance_fails_closed(self):
        variants = [{"state": "done", "family": "fam-alpha"},
                    {"state": "done", "family": "fam-beta"},
                    {"state": "done", "lane": {"family": "fam-beta"}},
                    {"state": "done", "family": "fam-delta"},
                    {"state": "running", "family": "fam-gamma"}, None]
        for variant in variants:
            with self.subTest(variant=variant):
                recs, reviewer = records(), Reviewer()
                recs["review-1"] = variant
                with self.assertRaises(PermissionError) as ctx:
                    cfr.run_cross_family_review(**run_kwargs(recs, reviewer))
                self.assertIn(str(ctx.exception), (
                    "no_independent_reviewer_family", "unproven_author_family"))
                self.assertEqual(len(reviewer.calls), 1)
                self.assertEqual(reviewer.calls[0][0]["family"], "fam-gamma")
        self.assertEqual(len(variants), 6)

    def test_truncation_fails_closed_with_zero_reviewer_calls(self):
        recs, reviewer = records(), Reviewer()
        kwargs = run_kwargs(recs, reviewer)
        kwargs["diff_text"] = "x" * 1001
        with self.assertRaises(PermissionError) as ctx:
            cfr.run_cross_family_review(**kwargs)
        self.assertTrue(str(ctx.exception).startswith(
            "human_review_required: diff_truncated"))
        self.assertEqual(reviewer.calls, [])

    def test_deadline_below_600_rejected(self):
        with self.assertRaises(ValueError):
            cfr.validate_deadline(599)
        self.assertIsNone(cfr.validate_deadline(600))
        self.assertIsNone(cfr.validate_deadline(600.0))
        recs, reviewer = records(), Reviewer()
        kwargs = run_kwargs(recs, reviewer)
        kwargs["deadline_s"] = 599
        with self.assertRaises(ValueError):
            cfr.run_cross_family_review(**kwargs)
        self.assertEqual(reviewer.calls, [])

    def test_exclusions_fail_closed(self):
        paths = [".github/workflows/check.yml", ".sov-qa/note.txt",
                 "sov_qa/tool.py", "rules/policy.md", "CODEOWNERS",
                 "docs/CODEOWNERS", "uv.toml", "pkg/uv.toml",
                 "requirements/base.txt", "npm-shrinkwrap.json",
                 "Makefile", "pkg/Makefile", "scripts/x.sh",
                 "pyproject.toml", "pkg/pyproject.toml", "uv.lock",
                 "pkg/uv.lock", "requirements.in", "pkg/requirements.in",
                 "setup.py", "pkg/setup.py", "setup.cfg", "pkg/setup.cfg",
                 "poetry.lock", "pkg/poetry.lock", "package.json",
                 "pkg/package.json", "Dockerfile", "pkg/Dockerfile",
                 "action.yml", "pkg/action.yml", "action.yaml",
                 "pkg/action.yaml", "requirements.txt", "pkg/requirements.txt"]
        for path in paths:
            with self.subTest(path=path):
                self.assertFalse(cfr.check_autonomous_eligible(
                    "owner/project", [path])["eligible"])
                recs, reviewer = records(), Reviewer()
                kwargs = run_kwargs(recs, reviewer)
                kwargs["changed_files"] = [path]
                with self.assertRaises(PermissionError) as ctx:
                    cfr.run_cross_family_review(**kwargs)
                self.assertTrue(str(ctx.exception).startswith(
                    "human_review_required"))
                self.assertEqual(reviewer.calls, [])
        self.assertFalse(cfr.check_autonomous_eligible(
            "owner/sov-qa", ["src/app.py"])["eligible"])
        recs, reviewer = records(), Reviewer()
        kwargs = run_kwargs(recs, reviewer)
        kwargs["previous_files"] = ["rules/old.md"]
        with self.assertRaises(PermissionError):
            cfr.run_cross_family_review(**kwargs)
        self.assertEqual(reviewer.calls, [])

    def test_renamed_and_test_paths_require_test_ids(self):
        cases = [(["src/app.py"], ["tests/test_old.py"]),
                 (["conftest.py"], []), (["pkg/conftest.py"], []),
                 (["pkg/foo_test.py"], []), (["tests/test_new.py"], [])]
        for changed, previous in cases:
            with self.subTest(changed=changed, previous=previous):
                recs, reviewer = records(), Reviewer()
                kwargs = run_kwargs(recs, reviewer)
                kwargs["changed_files"] = changed
                kwargs["previous_files"] = previous
                kwargs.pop("test_call_ids")
                with self.assertRaises(ValueError) as ctx:
                    cfr.run_cross_family_review(**kwargs)
                self.assertEqual(str(ctx.exception), "test_call_ids_required")
                self.assertEqual(reviewer.calls, [])
        recs, reviewer = records(), Reviewer()
        kwargs = run_kwargs(recs, reviewer)
        kwargs["changed_files"] = ["src/app.py"]
        kwargs["previous_files"] = ["tests/test_old.py"]
        result = cfr.run_cross_family_review(**kwargs)
        self.assertTrue(result["ok"])
        self.assertEqual(result["reviewer_family"], "fam-gamma")


class TokenAndTransportTests(unittest.TestCase):
    def write_token(self, folder, mode=0o400, text="unit-token", name="token", data=None):
        path = os.path.join(folder, name)
        if data is not None:
            with open(path, "wb") as handle:
                handle.write(data)
        else:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        os.chmod(path, mode)
        return path

    def test_token_file_mode_owner_and_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            good = self.write_token(folder)
            self.assertEqual(cfr.load_token_file(good), "unit-token")
            loose = self.write_token(folder, mode=0o600, name="loose")
            with self.assertRaises(PermissionError):
                cfr.load_token_file(loose)
            self.assertNotEqual(good, loose)
            link = os.path.join(folder, "link")
            os.symlink(good, link)
            with self.assertRaises(PermissionError):
                cfr.load_token_file(link)
            self.assertTrue(os.path.islink(link))
            with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1):
                with self.assertRaises(PermissionError):
                    cfr.load_token_file(good)
            self.assertEqual(cfr.load_token_file(good), "unit-token")

    def test_token_nonregular_oversized_control_and_utf8(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(PermissionError):
                cfr.load_token_file(folder)
            self.assertTrue(os.path.isdir(folder))
            big = self.write_token(folder, text="x" * 16385, name="big")
            with self.assertRaises(PermissionError):
                cfr.load_token_file(big)
            self.assertGreater(os.path.getsize(big), 16384)
            ctrl = self.write_token(folder, text="bad\x02token", name="ctrl")
            with self.assertRaises(PermissionError):
                cfr.load_token_file(ctrl)
            self.assertEqual(os.path.getsize(ctrl), 9)
            space = self.write_token(folder, text="bad token", name="space")
            with self.assertRaises(PermissionError):
                cfr.load_token_file(space)
            self.assertIn(" ", Path(space).read_text(encoding="utf-8"))
            bad8 = self.write_token(folder, name="bad8", data=b"\xff\xfe\xfd")
            with self.assertRaises(PermissionError):
                cfr.load_token_file(bad8)
            self.assertEqual(os.path.getsize(bad8), 3)
            empty = self.write_token(folder, text="", name="empty")
            with self.assertRaises(PermissionError):
                cfr.load_token_file(empty)
            self.assertEqual(os.path.getsize(empty), 0)

    def test_token_post_open_fstat_mismatch(self):
        with tempfile.TemporaryDirectory() as folder:
            good = self.write_token(folder)
            real = os.lstat(good)
            mode_fake = os.stat_result((0o100600, real.st_ino, real.st_dev, 1,
                                        os.geteuid(), os.getegid(), 10, 0, 0, 0))
            ino_fake = os.stat_result((0o100400, real.st_ino + 999, real.st_dev, 1,
                                       os.geteuid(), os.getegid(), 10, 0, 0, 0))
            uid_fake = os.stat_result((0o100400, real.st_ino, real.st_dev, 1,
                                       os.geteuid() + 1, os.getegid(), 10, 0, 0, 0))
            for fake in (mode_fake, ino_fake, uid_fake):
                with self.subTest(fake=fake):
                    with mock.patch.object(os, "fstat", return_value=fake):
                        with self.assertRaises(PermissionError):
                            cfr.load_token_file(good)
                    self.assertNotEqual(fake.st_ino, real.st_ino + 100000)
            self.assertEqual(cfr.load_token_file(good), "unit-token")

    def test_http_wiring_proxy_no_redirect_and_header(self):
        opener = FakeOpener()
        with mock.patch("urllib.request.build_opener", return_value=opener) as build:
            result = cfr.http_request(
                "GET", "https://broker.example.invalid/v1/calls/code-1", "unit-token")
        self.assertEqual(result, {"ok": True})
        handlers = build.call_args.args
        proxies = [h for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
        redirects = [h for h in handlers if isinstance(h, cfr._NoRedirect)]
        self.assertEqual(len(proxies), 1)
        self.assertEqual(proxies[0].proxies, {})
        self.assertEqual(len(redirects), 1)
        self.assertIsInstance(redirects[0], urllib.request.HTTPRedirectHandler)
        self.assertEqual(opener.request.get_header("Authorization"),
                         "Bear" + "er unit-token")
        with self.assertRaises(PermissionError):
            cfr._NoRedirect().redirect_request(
                None, None, 302, "Found", {}, "https://x.example.invalid/")
        self.assertEqual(build.call_count, 1)

    def test_http_unsafe_url_and_response_size_limit(self):
        for url in ("http://example.com", "https://api.github.com/x?q=1",
                    "https://broker.example.invalid/x#frag"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    cfr.http_request("GET", url, "unit-token")
                self.assertIn("://", url)
        opener = FakeOpener(FakeResponse(b"x" * 20))
        with mock.patch("urllib.request.build_opener", return_value=opener):
            with self.assertRaises(PermissionError) as ctx:
                cfr.http_request("GET", "https://broker.example.invalid/v1/calls/code-1",
                                 "unit-token", limit=5)
        self.assertEqual(str(ctx.exception), "human_review_required: response_too_large")
        self.assertIsNotNone(opener.request)


if __name__ == "__main__":
    unittest.main()
