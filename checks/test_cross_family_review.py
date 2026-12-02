"""Tests for checks/cross_family_review.py."""
import contextlib
import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import cross_family_review as cfr

HEAD_SHA = "a" * 40
REPO = "sovereignworks/gateway"
SAMPLE = "sample-" + "value-" + "12345"
LANES = [
    {"family": "openai", "client": "codex", "service": "openai", "model": "gpt"},
    {"family": "meta", "client": "muse", "service": "meta", "model": "muse"},
    {"family": "google", "client": "gemini", "service": "google", "model": "gemini"},
    {"family": "xai", "client": "grok-build", "service": "xai", "model": "grok"},
]
EXCLUDED_CASES = [
    ("sovereignworks/sov-qa", ["app.py"]),
    (REPO, [".github/workflows/ci.yml"]),
    (REPO, [".sov-qa/approved-behaviour-changes"]),
    (REPO, ["sov_qa/test_gate.py"]),
    (REPO, ["rules/x.yml"]),
    (REPO, ["CODEOWNERS"]),
    (REPO, ["../escape.py"]),
    (REPO, ["src/../../escape.py"]),
    (REPO, ["sov_agent_lite/router.py", ".sov-qa/approved-behaviour-changes"]),
    (REPO, [""]),
    (REPO, []),
]
DEPENDENCY_FILES = ["pyproject.toml", "pkg/pyproject.toml", "uv.lock", "requirements.txt",
                    "requirements-dev.txt", "package.json", "ui/package-lock.json"]


def _call_fn(calls, verdict="APPROVE"):
    def _run(lane, prompt, deadline_s):
        calls.append({"lane": lane, "prompt": prompt, "deadline_s": deadline_s})
        return {"verdict": verdict, "findings": [], "summary": "summary", "call_id": "call-123"}
    return _run


def _run_review(changed, call_fn, code="codex", test="muse", lanes=None):
    kwargs = {}
    if lanes is not None:
        kwargs["lanes"] = lanes
    return cfr.run_cross_family_review(
        REPO, HEAD_SHA, changed, "diff", code_author_family=code,
        test_author_family=test, broker_url="https://broker.invalid",
        token_file=None, call_fn=call_fn, **kwargs)


def _write_sample(directory, name="sample.txt", mode=0o400):
    path = pathlib.Path(directory) / name
    path.write_text(SAMPLE, encoding="utf-8")
    path.chmod(mode)
    return str(path)


def _stat_with_uid(real, uid):
    return os.stat_result((real.st_mode, real.st_ino, real.st_dev, real.st_nlink,
                           uid, real.st_gid, real.st_size, int(real.st_atime),
                           int(real.st_mtime), int(real.st_ctime)))


class _FailingOpener:
    def __init__(self, value):
        self._value = value

    def open(self, request, timeout=None):
        raise RuntimeError("upstream failed " + self._value)


def _argv(diff_path, changed):
    args = ["--repo", REPO, "--head-sha", HEAD_SHA, "--diff-file", str(diff_path),
            "--code-author-family", "codex", "--broker-url", "https://broker.invalid"]
    for path in changed:
        args.extend(["--changed-file", path])
    return args


def _invoke_main(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cfr.main(argv)
    return code, json.loads(out.getvalue())


class NormalizeFamilyTests(unittest.TestCase):
    def test_canonical_aliases(self):
        cases = [("codex", "openai"), ("muse", "meta"), ("agy", "google"),
                 ("neon", "google"), ("grok-build", "xai"), (" Codex ", "openai")]
        for given, expected in cases:
            self.assertEqual(cfr.normalize_family(given), expected)

    def test_unknown_family_raises_value_error(self):
        with self.assertRaises(ValueError) as caught:
            cfr.normalize_family("unknown-family")
        self.assertEqual(str(caught.exception), "unknown_model_family")


class EligibilityTests(unittest.TestCase):
    def test_valid_change_is_eligible(self):
        result = cfr.check_autonomous_eligible(REPO, ["app.py"])
        self.assertIs(result["eligible"], True)
        self.assertEqual(result["reasons"], [])

    def test_excluded_cases_fail_check(self):
        for repo, changed in EXCLUDED_CASES:
            result = cfr.check_autonomous_eligible(repo, changed)
            self.assertIs(result["eligible"], False)
            self.assertNotEqual(result["reasons"], [])

    def test_excluded_cases_never_invoke_call_fn(self):
        for repo, changed in EXCLUDED_CASES:
            calls = []
            with self.assertRaises(PermissionError):
                cfr.run_cross_family_review(
                    repo, HEAD_SHA, changed, "diff", code_author_family="codex",
                    test_author_family="muse", broker_url="https://broker.invalid",
                    token_file=None, call_fn=_call_fn(calls))
            self.assertEqual(calls, [])


class ReviewerSelectionTests(unittest.TestCase):
    def test_codex_and_muse_pick_third_family(self):
        lane = cfr.select_reviewer_lane("codex", "muse", ["tests/test_x.py"], LANES)
        self.assertEqual(lane["family"], "google")
        self.assertNotIn(lane["family"], ["openai", "meta"])

    def test_test_file_without_test_author_raises_value_error(self):
        for changed in (["tests/test_x.py"], ["conftest.py"]):
            with self.assertRaises(ValueError):
                cfr.select_reviewer_lane("codex", None, changed, LANES)
            self.assertEqual(changed[0].endswith(".py"), True)

    def test_only_code_and_test_families_raise_permission_error(self):
        with self.assertRaises(PermissionError) as caught:
            cfr.select_reviewer_lane("codex", "muse", ["tests/test_x.py"], LANES[:2])
        self.assertEqual(str(caught.exception), "no_independent_reviewer_family")

    def test_alias_lanes_normalize_and_require_third_family(self):
        alias_lanes = [
            {"family": "gpt", "client": "codex", "service": "openai", "model": "gpt"},
            {"family": "muse", "client": "muse", "service": "meta", "model": "muse"},
            {"family": "gemini", "client": "gemini", "service": "google", "model": "gemini"},
        ]
        lane = cfr.select_reviewer_lane(
            "codex", "meta", ["tests/test_x.py"], alias_lanes)
        code_fam = cfr.normalize_family("codex")
        test_fam = cfr.normalize_family("meta")
        rev_fam = cfr.normalize_family(lane["family"])
        self.assertEqual(code_fam, "openai")
        self.assertEqual(test_fam, "meta")
        self.assertEqual(rev_fam, "google")
        self.assertEqual(len({code_fam, test_fam, rev_fam}), 3)
        only_alias_lanes = [
            {"family": "chatgpt", "client": "codex", "service": "openai", "model": "gpt"},
            {"family": "muse", "client": "muse", "service": "meta", "model": "muse"},
        ]
        with self.assertRaises(PermissionError) as caught:
            cfr.select_reviewer_lane(
                "codex", "meta", ["tests/test_x.py"], only_alias_lanes)
        self.assertEqual(str(caught.exception), "no_independent_reviewer_family")

    def test_run_review_test_file_without_test_author_never_calls(self):
        calls = []
        with self.assertRaises(ValueError):
            _run_review(["tests/test_x.py"], _call_fn(calls), test=None)
        self.assertEqual(calls, [])


class VerdictTests(unittest.TestCase):
    def test_approve_records_families_and_call_id(self):
        calls = []
        result = _run_review(["app.py", "tests/test_x.py"], _call_fn(calls))
        self.assertIs(result["ok"], True)
        self.assertEqual(result["verdict"], "APPROVE")
        self.assertEqual(result["code_author_family"], "openai")
        self.assertEqual(result["test_author_family"], "meta")
        self.assertEqual(result["reviewer_family"], "anthropic")
        self.assertEqual(result["call_id"], "call-123")
        self.assertEqual(len(calls), 1)

    def test_request_changes_is_not_ok(self):
        calls = []
        result = _run_review(["app.py"], _call_fn(calls, verdict="REQUEST_CHANGES"))
        self.assertIs(result["ok"], False)
        self.assertEqual(result["verdict"], "REQUEST_CHANGES")
        self.assertEqual(len(calls), 1)

    def test_garbage_verdict_is_not_ok(self):
        calls = []
        result = _run_review(["app.py"], _call_fn(calls, verdict="UNRECOGNISED"))
        self.assertIs(result["ok"], False)
        self.assertEqual(result["verdict"], "INVALID")
        self.assertEqual(len(calls), 1)


class TokenTests(unittest.TestCase):
    def test_valid_0400_token_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_sample(tmp)
            self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o400)
            self.assertEqual(cfr._load_token(path), SAMPLE)

    def test_refuses_0600_and_0644(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index, mode in enumerate((0o600, 0o644)):
                path = _write_sample(tmp, name="sample-%d.txt" % index, mode=mode)
                with self.assertRaises(PermissionError) as caught:
                    cfr._load_token(path)
                self.assertEqual(str(caught.exception), "invalid_token_file")

    def test_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = _write_sample(tmp)
            link = pathlib.Path(tmp) / "linked.txt"
            link.symlink_to(target)
            self.assertIs(link.is_symlink(), True)
            with self.assertRaises(PermissionError) as caught:
                cfr._load_token(str(link))
            self.assertEqual(str(caught.exception), "invalid_token_file")

    def test_refuses_non_owner_lstat(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_sample(tmp)
            fake = _stat_with_uid(os.lstat(path), os.lstat(path).st_uid + 1)
            with mock.patch.object(os, "lstat", return_value=fake):
                with self.assertRaises(PermissionError) as caught:
                    cfr._load_token(path)
            self.assertEqual(str(caught.exception), "invalid_token_file")

    def test_refuses_non_owner_fstat(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_sample(tmp)
            fake = _stat_with_uid(os.stat(path), os.stat(path).st_uid + 1)
            with mock.patch.object(os, "fstat", return_value=fake):
                with self.assertRaises(PermissionError) as caught:
                    cfr._load_token(path)
            self.assertEqual(str(caught.exception), "invalid_token_file")

    def test_transport_error_never_leaks_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_sample(tmp)
            opener = _FailingOpener(SAMPLE)
            with mock.patch.object(cfr.urllib.request, "build_opener", return_value=opener):
                with self.assertRaises(RuntimeError) as caught:
                    cfr._broker_review(LANES[2], "prompt", 30, "https://broker.invalid", path)
            self.assertEqual(str(caught.exception), "broker_request_failed")
            self.assertNotIn(SAMPLE, str(caught.exception))
            self.assertIs(caught.exception.__suppress_context__, True)
            self.assertIsNone(caught.exception.__cause__)

    def test_redirect_is_refused(self):
        handler = cfr._NoRedirect()
        with self.assertRaises(RuntimeError) as caught:
            handler.redirect_request(None, None, 302, "Found", {}, "https://example.invalid/")
        self.assertEqual(str(caught.exception), "broker_redirect_refused")


class Hardening1618Tests(unittest.TestCase):
    def test_previous_excluded_path_blocks_eligibility(self):
        result = cfr.check_autonomous_eligible(
            "sovereignworks/sov-agent", ["docs/moved.yml"],
            previous_files=[".github/workflows/ci.yml"])
        self.assertIs(result["eligible"], False)
        self.assertIn("excluded_path:.github/workflows/ci.yml", result["reasons"])

    def test_previous_excluded_path_never_invokes_call_fn(self):
        calls = []
        with self.assertRaises(PermissionError) as caught:
            cfr.run_cross_family_review(
                "sovereignworks/sov-agent", HEAD_SHA, ["docs/moved.yml"], "diff",
                code_author_family="codex", test_author_family="muse",
                broker_url="https://broker.invalid", token_file=None,
                call_fn=_call_fn(calls), previous_files=[".github/workflows/ci.yml"])
        self.assertIs(str(caught.exception).startswith("human_review_required"), True)
        self.assertEqual(calls, [])

    def test_main_previous_excluded_path_returns_one_without_broker(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff = pathlib.Path(tmp) / "change.diff"
            diff.write_text("diff", encoding="utf-8")
            payload = {"verdict": "APPROVE", "findings": [], "summary": "ok"}
            broker = mock.MagicMock(return_value=(payload, "call-995"))
            argv = _argv(diff, ["docs/moved.yml"])
            argv.extend(["--previous-file", ".github/workflows/ci.yml"])
            with mock.patch.object(cfr, "_broker_review", broker):
                code, out = _invoke_main(argv)
            self.assertEqual(code, 1)
            self.assertIs(out["ok"], False)
            self.assertEqual(out["verdict"], "INVALID")
            self.assertEqual(broker.call_count, 0)

    def test_dependency_files_fail_eligibility(self):
        for path in DEPENDENCY_FILES:
            with self.subTest(path=path):
                result = cfr.check_autonomous_eligible(REPO, [path])
                self.assertIs(result["eligible"], False)
                self.assertIn("excluded_path:" + path, result["reasons"])

    def test_dependency_files_never_invoke_call_fn(self):
        for path in DEPENDENCY_FILES:
            with self.subTest(path=path):
                calls = []
                with self.assertRaises(PermissionError) as caught:
                    _run_review([path], _call_fn(calls))
                self.assertIs(str(caught.exception).startswith("human_review_required"), True)
                self.assertEqual(calls, [])


class CliTests(unittest.TestCase):
    def test_main_approve_returns_zero_and_valid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff = pathlib.Path(tmp) / "change.diff"
            diff.write_text("diff", encoding="utf-8")
            payload = {"verdict": "APPROVE", "findings": [], "summary": "ok"}
            with mock.patch.object(cfr, "_broker_review", return_value=(payload, "call-999")):
                code, out = _invoke_main(_argv(diff, ["app.py"]))
            self.assertEqual(code, 0)
            self.assertIs(out["ok"], True)
            self.assertEqual(out["verdict"], "APPROVE")
            self.assertEqual(out["call_id"], "call-999")

    def test_main_request_changes_returns_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff = pathlib.Path(tmp) / "change.diff"
            diff.write_text("diff", encoding="utf-8")
            payload = {"verdict": "REQUEST_CHANGES", "findings": [], "summary": "no"}
            with mock.patch.object(cfr, "_broker_review", return_value=(payload, "call-998")):
                code, out = _invoke_main(_argv(diff, ["app.py"]))
            self.assertEqual(code, 1)
            self.assertIs(out["ok"], False)
            self.assertEqual(out["verdict"], "REQUEST_CHANGES")

    def test_main_excluded_path_returns_one_without_broker(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff = pathlib.Path(tmp) / "change.diff"
            diff.write_text("diff", encoding="utf-8")
            payload = {"verdict": "APPROVE", "findings": [], "summary": "ok"}
            broker = mock.MagicMock(return_value=(payload, "call-997"))
            with mock.patch.object(cfr, "_broker_review", broker):
                code, out = _invoke_main(_argv(diff, [".github/workflows/ci.yml"]))
            self.assertEqual(code, 1)
            self.assertIs(out["ok"], False)
            self.assertEqual(out["verdict"], "INVALID")
            self.assertEqual(broker.call_count, 0)

    def test_main_test_file_without_test_author_returns_one_without_broker(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff = pathlib.Path(tmp) / "change.diff"
            diff.write_text("diff", encoding="utf-8")
            payload = {"verdict": "APPROVE", "findings": [], "summary": "ok"}
            broker = mock.MagicMock(return_value=(payload, "call-996"))
            with mock.patch.object(cfr, "_broker_review", broker):
                code, out = _invoke_main(_argv(diff, ["tests/test_x.py"]))
            self.assertEqual(code, 1)
            self.assertIs(out["ok"], False)
            self.assertEqual(broker.call_count, 0)


if __name__ == "__main__":
    unittest.main()
