"""Tests for checks/mutation_gate.py with real temporary git repositories."""

import contextlib
import io
import json
from pathlib import Path
import py_compile
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mutation_gate

TEST_CMD = [sys.executable, "-m", "unittest", "test_app"]
BASE_APP = """def check(value):
    return value
"""
STRONG_APP = """def check(value):
    if value < 0:
        raise ValueError("negative")
    return value
"""
STRONG_TEST = """import unittest

import app


class CheckTests(unittest.TestCase):
    def test_negative_rejected(self):
        with self.assertRaises(ValueError):
            app.check(-1)

    def test_positive_returned(self):
        self.assertEqual(app.check(3), 3)
"""
WEAK_TEST = """import unittest

import app


class CheckTests(unittest.TestCase):
    def test_positive_returned(self):
        self.assertEqual(app.check(3), 3)
"""
FAILING_TEST = """import unittest


class FailingTests(unittest.TestCase):
    def test_fails(self):
        self.assertEqual(1, 2)
"""
OLD_BASE = """def old_check(value):
    if value < 0:
        raise ValueError("negative")
    return value


def check(value):
    return value
"""
OLD_HEAD = """def old_check(value):
    if value < 0:
        raise ValueError("negative")
    return value


def check(value):
    if value < 0:
        raise ValueError("negative")
    return value
"""
TIMEOUT_BASE = """import time


def run(flag):
    while flag is True:
        time.sleep(0.05)
    return "done"
"""
TIMEOUT_HEAD = """import time


def run(flag):
    while flag:
        time.sleep(0.05)
    return "done"
"""
TIMEOUT_TEST = """import unittest

import app


class RunTests(unittest.TestCase):
    def test_stopped(self):
        self.assertEqual(app.run(False), "done")
"""


class MutationGateTests(unittest.TestCase):
    def _git(self, repo, *args):
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True, capture_output=True, text=True,
        )

    def _write(self, repo, relative, content):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self.assertEqual(path.read_text(encoding="utf-8"), content)  # allow-source-read: verifies temporary fixture restoration

    def _commit(self, repo, message):
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", message)
        sha = self._git(repo, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(len(sha), 40)
        return sha

    def _repo(self, root, base_files, head_files):
        repo = root / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        self._git(repo, "config", "user.name", "Mutation Gate Tests")
        self._git(repo, "config", "user.email", "mutation-gate@example.invalid")
        for relative, content in base_files.items():
            self._write(repo, relative, content)
        base = self._commit(repo, "base")
        for relative, content in head_files.items():
            self._write(repo, relative, content)
        head = self._commit(repo, "head")
        self.assertNotEqual(base, head)
        return repo, base, head

    def _strong_repo(self, root, test_source):
        return self._repo(
            root,
            {"app.py": BASE_APP, "test_app.py": test_source},
            {"app.py": STRONG_APP, "test_app.py": test_source},
        )

    def test_changed_guard_killed_and_original_restored(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._strong_repo(Path(tmp), STRONG_TEST)
            original = (repo / "app.py").read_bytes()  # test_gate: allow-source-read: verifies temporary fixture restoration
            result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
            self.assertTrue(result["ok"])
            self.assertGreaterEqual(result["mutants"], 2)
            self.assertEqual(result["killed"], result["mutants"])
            self.assertEqual(result["survived"], [])
            self.assertEqual(result["files"], ["app.py"])
            self.assertEqual((repo / "app.py").read_bytes(), original)  # test_gate: allow-source-read: verifies temporary fixture restoration
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), STRONG_APP)  # test_gate: allow-source-read: verifies temporary fixture restoration

    def test_stale_pyc_cache_cannot_flip_mutant_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._strong_repo(Path(tmp), STRONG_TEST)
            py_compile.compile(str(repo / "app.py"), doraise=True)
            cache = repo / "__pycache__"
            self.assertTrue(list(cache.glob("app.*.pyc")))
            result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
            self.assertTrue(result["ok"])
            self.assertGreaterEqual(result["mutants"], 2)
            self.assertEqual(result["killed"], result["mutants"])
            self.assertEqual(result["survived"], [])
            self.assertFalse(list(cache.glob("app.*.pyc")) if cache.exists() else [])

    def test_weak_test_lets_raise_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._strong_repo(Path(tmp), WEAK_TEST)
            result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
            self.assertFalse(result["ok"])
            self.assertEqual(result["mutants"], 2)
            self.assertEqual(result["killed"], 1)
            self.assertEqual(result["survived"], [{
                "file": "app.py", "kind": "raise", "line": 3,
                "code": 'raise ValueError("negative")',
            }])
            self.assertEqual(result["survived"][0]["file"], "app.py")
            self.assertEqual(result["survived"][0]["kind"], "raise")
            self.assertEqual(result["survived"][0]["line"], 3)

    def test_unchanged_lines_are_not_mutated(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._repo(
                Path(tmp),
                {"app.py": OLD_BASE, "test_app.py": STRONG_TEST},
                {"app.py": OLD_HEAD, "test_app.py": STRONG_TEST},
            )
            result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
            self.assertTrue(result["ok"])
            self.assertEqual(result["mutants"], 2)
            self.assertEqual(result["killed"], 2)
            self.assertEqual(result["survived"], [])
            self.assertEqual(result["files"], ["app.py"])

    def test_excluded_paths_produce_zero_mutants(self):
        excluded = [
            "tests/sample.py", "test_widget.py", "widget_test.py",
            "conftest.py", ".github/check.py", ".sov-qa/check.py",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._repo(
                Path(tmp),
                {name: BASE_APP for name in excluded},
                {name: STRONG_APP for name in excluded},
            )
            result = mutation_gate.run_mutation_gate(
                repo, base, head, [sys.executable, "-c", ""])
            self.assertTrue(result["ok"])
            self.assertEqual(result["mutants"], 0)
            self.assertEqual(result["killed"], 0)
            self.assertEqual(result["survived"], [])
            self.assertEqual(result["files"], [])

    def test_baseline_failure_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._strong_repo(Path(tmp), FAILING_TEST)
            result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "baseline_tests_failed")
            self.assertEqual(result["mutants"], 2)
            self.assertEqual(result["killed"], 0)
            self.assertEqual(result["survived"], [])

    def test_mutant_limit_exceeded_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._strong_repo(Path(tmp), STRONG_TEST)
            result = mutation_gate.run_mutation_gate(
                repo, base, head, TEST_CMD, max_mutants=1)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "mutant_limit_exceeded")
            self.assertEqual(result["mutants"], 2)
            self.assertEqual(result["killed"], 0)
            self.assertEqual(result["survived"], [])

    def test_timeout_counts_as_killed_and_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._repo(
                Path(tmp),
                {"app.py": TIMEOUT_BASE, "test_app.py": TIMEOUT_TEST},
                {"app.py": TIMEOUT_HEAD, "test_app.py": TIMEOUT_TEST},
            )
            original = (repo / "app.py").read_bytes()  # test_gate: allow-source-read: verifies temporary fixture restoration
            result = mutation_gate.run_mutation_gate(
                repo, base, head, TEST_CMD, timeout_s=3.0)
            self.assertTrue(result["ok"])
            self.assertEqual(result["mutants"], 1)
            self.assertEqual(result["killed"], 1)
            self.assertEqual(result["survived"], [])
            self.assertEqual((repo / "app.py").read_bytes(), original)  # test_gate: allow-source-read: verifies temporary fixture restoration
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), TIMEOUT_HEAD)  # test_gate: allow-source-read: verifies temporary fixture restoration

    def test_cli_main_returns_zero_when_all_killed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._strong_repo(Path(tmp), STRONG_TEST)
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = mutation_gate.main([
                    "--repo", str(repo), "--base", base, "--head", head,
                    "--timeout-s", "30", "--test-cmd", "--",
                    sys.executable, "-m", "unittest", "test_app",
                ])
            payload = json.loads(buffer.getvalue())
            self.assertEqual(code, 0)
            self.assertTrue(payload["ok"])
            self.assertGreaterEqual(payload["mutants"], 2)
            self.assertEqual(payload["killed"], payload["mutants"])
            self.assertEqual(payload["survived"], [])

    def test_cli_main_returns_one_on_survivor(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._strong_repo(Path(tmp), WEAK_TEST)
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = mutation_gate.main([
                    "--repo", str(repo), "--base", base, "--head", head,
                    "--timeout-s", "30", "--test-cmd", "--",
                    sys.executable, "-m", "unittest", "test_app",
                ])
            payload = json.loads(buffer.getvalue())
            self.assertEqual(code, 1)
            self.assertFalse(payload["ok"])
            self.assertEqual(len(payload["survived"]), 1)
            self.assertEqual(payload["survived"][0]["file"], "app.py")
            self.assertEqual(payload["survived"][0]["kind"], "raise")
            self.assertEqual(payload["survived"][0]["line"], 3)


if __name__ == "__main__":
    unittest.main()
