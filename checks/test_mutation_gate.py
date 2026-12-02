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
MULTI_BASE = """def add(x, y):
    return x + y


def check(x, y):
    if (
        x > 0
        and y > 0
    ): raise ValueError("bad")
    return x + y
"""
MULTI_HEAD = MULTI_BASE.replace("and y > 0", "and y > 1")
MULTI_WEAK = """import unittest

import app


class CheckTests(unittest.TestCase):
    def test_add(self):
        self.assertEqual(app.add(2, 3), 5)
"""
MULTI_STRONG = """import unittest

import app


class CheckTests(unittest.TestCase):
    def test_boundary_rejected(self):
        with self.assertRaises(ValueError):
            app.check(1, 2)

    def test_boundary_allowed(self):
        self.assertEqual(app.check(1, 1), 2)
"""
ERROR_HEAD = """def check(value):
    if value < 0:
        return 1 // 0
    return value
"""
IMPORT_HEAD = """if False:
    import mutant_missing_module


def check(value):
    return value
"""
RENAME_BASE = "".join(
    f"def h{i}(v): return v + {i}\n" for i in range(12)
) + "def helper_a(v): return v\n" + 'def check(x):\n    if x < 0:\n        raise ValueError("neg")\n    return x\n'
RENAME_HEAD = RENAME_BASE.replace("if x < 0:", "if x < 1:")
RENAME_WEAK = """import unittest

import new_mod as app


class CheckTests(unittest.TestCase):
    def test_helper_returned(self):
        self.assertEqual(app.helper_a(1), 1)
"""
RENAME_STRONG = STRONG_TEST.replace("import app", "import new_mod as app")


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

    def _rename_repo(self, root, test_source):
        repo = root / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        self._git(repo, "config", "user.name", "Mutation Gate Tests")
        self._git(repo, "config", "user.email", "mutation-gate@example.invalid")
        self._write(repo, "old_mod.py", RENAME_BASE)
        self._write(repo, "test_app.py", test_source)
        base = self._commit(repo, "base")
        self._git(repo, "mv", "old_mod.py", "new_mod.py")
        self._write(repo, "new_mod.py", RENAME_HEAD)
        head = self._commit(repo, "head")
        self.assertNotEqual(base, head)
        return repo, base, head

    def test_changed_guard_killed_and_original_restored(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._strong_repo(Path(tmp), STRONG_TEST)
            original = (repo / "app.py").read_bytes()  # test_gate: allow-source-read: verifies temporary fixture restoration
            result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
            self.assertTrue(result["ok"])
            self.assertGreaterEqual(result["mutants"], 2)
            self.assertEqual(result["killed"], result["mutants"])
            self.assertEqual(result["survived"], [])
            self.assertEqual(result["crashed"], [])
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
            self.assertEqual(result["crashed"], [])
            self.assertFalse(list(cache.glob("app.*.pyc")) if cache.exists() else [])

    def test_weak_test_lets_raise_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._strong_repo(Path(tmp), WEAK_TEST)
            result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
            self.assertFalse(result["ok"])
            self.assertEqual(result["mutants"], 2)
            self.assertEqual(result["killed"], 0)
            self.assertEqual(len(result["crashed"]), 1)
            self.assertEqual(result["crashed"][0]["kind"], "if")
            self.assertEqual(
                result["crashed"][0]["reason"],
                "crash_without_assertion_failure",
            )
            self.assertEqual(len(result["survived"]), 1)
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
            self.assertEqual(result["crashed"], [])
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
            self.assertEqual(result["crashed"], [])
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
            self.assertEqual(result["crashed"], [])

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
            self.assertEqual(result["crashed"], [])

    def test_timeout_reported_as_crash_not_killed_and_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._repo(
                Path(tmp),
                {"app.py": TIMEOUT_BASE, "test_app.py": TIMEOUT_TEST},
                {"app.py": TIMEOUT_HEAD, "test_app.py": TIMEOUT_TEST},
            )
            original = (repo / "app.py").read_bytes()  # test_gate: allow-source-read: verifies temporary fixture restoration
            result = mutation_gate.run_mutation_gate(
                repo, base, head, TEST_CMD, timeout_s=3.0)
            self.assertFalse(result["ok"])
            self.assertEqual(result["mutants"], 1)
            self.assertEqual(result["killed"], 0)
            self.assertEqual(result["survived"], [])
            self.assertEqual(len(result["crashed"]), 1)
            self.assertEqual(result["crashed"][0]["reason"], "timeout")
            self.assertEqual((repo / "app.py").read_bytes(), original)  # test_gate: allow-source-read: verifies temporary fixture restoration
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), TIMEOUT_HEAD)  # test_gate: allow-source-read: verifies temporary fixture restoration

    def test_error_only_mutant_crash_is_not_counted_as_killed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._repo(
                Path(tmp),
                {"app.py": BASE_APP, "test_app.py": WEAK_TEST},
                {"app.py": ERROR_HEAD, "test_app.py": WEAK_TEST},
            )
            result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
            self.assertFalse(result["ok"])
            self.assertEqual(result["killed"], 0)
            self.assertGreaterEqual(len(result["crashed"]), 1)
            self.assertEqual(
                result["crashed"][0]["reason"],
                "crash_without_assertion_failure",
            )
            self.assertEqual(result["survived"], [])

    def test_import_error_crash_is_not_counted_as_killed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, head = self._repo(
                Path(tmp),
                {"app.py": BASE_APP, "test_app.py": WEAK_TEST},
                {"app.py": IMPORT_HEAD, "test_app.py": WEAK_TEST},
            )
            result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
            self.assertFalse(result["ok"])
            self.assertEqual(result["killed"], 0)
            self.assertGreaterEqual(len(result["crashed"]), 1)
            self.assertEqual(
                result["crashed"][0]["reason"],
                "crash_without_assertion_failure",
            )
            self.assertEqual(result["survived"], [])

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
            self.assertEqual(payload["crashed"], [])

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
            self.assertEqual(payload["killed"], 0)
            self.assertEqual(len(payload["crashed"]), 1)
            self.assertEqual(payload["crashed"][0]["kind"], "if")
            self.assertEqual(
                payload["crashed"][0]["reason"],
                "crash_without_assertion_failure",
            )
            self.assertEqual(len(payload["survived"]), 1)
            self.assertEqual(payload["survived"][0]["file"], "app.py")
            self.assertEqual(payload["survived"][0]["kind"], "raise")
            self.assertEqual(payload["survived"][0]["line"], 3)

    def test_multiline_if_continuation_line_change_is_mutated(self):
        for source, expect_ok in ((MULTI_WEAK, False), (MULTI_STRONG, True)):
            with self.subTest(expect_ok=expect_ok):
                with tempfile.TemporaryDirectory() as tmp:
                    repo, base, head = self._repo(
                        Path(tmp),
                        {"app.py": MULTI_BASE, "test_app.py": source},
                        {"app.py": MULTI_HEAD, "test_app.py": source},
                    )
                    result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
                    self.assertGreaterEqual(result["mutants"], 1)
                    self.assertEqual(result["ok"], expect_ok)
                    self.assertEqual(result["crashed"], [])
                    if expect_ok:
                        self.assertGreaterEqual(result["killed"], 1)
                        self.assertEqual(result["killed"], result["mutants"])
                        self.assertEqual(result["survived"], [])
                    else:
                        self.assertGreaterEqual(len(result["survived"]), 1)
                        self.assertEqual(result["survived"][0]["file"], "app.py")
                        self.assertEqual(result["survived"][0]["kind"], "if")

    def test_renamed_and_edited_file_is_mutated(self):
        for source, expect_ok in ((RENAME_WEAK, False), (RENAME_STRONG, True)):
            with self.subTest(expect_ok=expect_ok):
                with tempfile.TemporaryDirectory() as tmp:
                    repo, base, head = self._rename_repo(Path(tmp), source)
                    name_status = self._git(
                        repo, "diff", "-M", "--name-status", base, head).stdout
                    self.assertTrue(
                        any(line.startswith("R") for line in name_status.splitlines()),
                        name_status,
                    )
                    result = mutation_gate.run_mutation_gate(repo, base, head, TEST_CMD)
                    self.assertGreaterEqual(result["mutants"], 1)
                    self.assertIn("new_mod.py", result["files"])
                    self.assertEqual(result["ok"], expect_ok)
                    self.assertEqual(result["crashed"], [])
                    if expect_ok:
                        self.assertGreaterEqual(result["killed"], 1)
                        self.assertEqual(result["killed"], result["mutants"])
                        self.assertEqual(result["survived"], [])
                    else:
                        self.assertGreaterEqual(len(result["survived"]), 1)
                        self.assertTrue(any(
                            item["file"] == "new_mod.py" for item in result["survived"]))


if __name__ == "__main__":
    unittest.main()
