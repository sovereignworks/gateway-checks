"""Fail closed when tests do not detect mutations of changed Python guards."""

import argparse
import ast
import io
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import tokenize


KINDS = {ast.Raise: "raise", ast.If: "if", ast.While: "while"}
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _has_assertion_failure(stdout: str, stderr: str) -> bool:
    return re.search(r"(?m)^FAIL:\s+", stdout + "\n" + stderr) is not None


def _relative_path(raw):
    if raw.startswith('"'):
        raw = ast.literal_eval(raw).encode("latin1").decode("utf-8", "surrogateescape")
    if not raw.startswith("b/"):
        raise ValueError("invalid_diff_path")
    raw = raw[2:]
    path = PurePosixPath(raw)
    windows = PureWindowsPath(raw)
    if (not raw or path.is_absolute() or windows.drive or windows.root
            or ".." in path.parts or ".." in windows.parts or "\x00" in raw):
        raise ValueError("unsafe_diff_path")
    return path


def _excluded(path):
    return ("tests" in path.parts
            or path.parts[0] in {".github", ".sov-qa", "rules"}
            or path.name == "conftest.py"
            or path.name.startswith("test_")
            or path.name.endswith("_test.py"))


def changed_python_lines(repo: Path, base: str, head: str) -> dict[str, set[int]]:
    for revision in (base, head):
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-fA-F]{4,64}", revision):
            raise ValueError("expected_commit_sha")
    result = subprocess.run(
        ["git", "-C", str(repo), "diff", "--no-color", "--no-renames", "-U0", "--diff-filter=AM",
         base, head, "--", "*.py"],
        capture_output=True, text=True, encoding="utf-8", errors="surrogateescape",
        check=True, shell=False,
    )
    changed = {}
    current = None
    remaining = 0
    for line in result.stdout.splitlines():
        if line.startswith("diff --git "):
            current, remaining = None, 0
        elif remaining:
            if line.startswith(("+", " ")):
                remaining -= 1
        elif line.startswith("+++ "):
            path = _relative_path(line[4:])
            current = None if _excluded(path) else path.as_posix()
        else:
            match = HUNK.match(line)
            if match:
                start = int(match.group(1))
                count = int(match.group(2)) if match.group(2) is not None else 1
                remaining = count
                if current is not None and count:
                    changed.setdefault(current, set()).update(range(start, start + count))
    return changed


def find_guard_targets(source: str, changed_lines: set[int]) -> list[tuple[str, int, int]]:
    return sorted(
        (KINDS[type(node)], node.lineno, node.col_offset)
        for node in ast.walk(ast.parse(source))
        if type(node) in KINDS and any(
            line in changed_lines
            for line in range(node.lineno, (getattr(node, "end_lineno", None) or node.lineno) + 1)
        )
    )


def apply_mutation(source: str, kind: str, lineno: int, col_offset: int) -> str:
    if kind not in KINDS.values():
        raise ValueError("unknown_guard_kind")

    class Mutator(ast.NodeTransformer):
        done = False

        def matches(self, node):
            return (not self.done and KINDS.get(type(node)) == kind
                    and node.lineno == lineno and node.col_offset == col_offset)

        def visit_Raise(self, node):
            if self.matches(node):
                self.done = True
                return ast.copy_location(ast.Pass(), node)
            return self.generic_visit(node)

        def condition(self, node):
            if self.matches(node):
                self.done = True
                node.test = ast.copy_location(
                    ast.UnaryOp(op=ast.Not(), operand=node.test), node.test
                )
            return self.generic_visit(node)

        visit_If = condition
        visit_While = condition

    transformer = Mutator()
    tree = transformer.visit(ast.parse(source))
    if not transformer.done:
        raise ValueError("guard_target_not_found")
    return ast.unparse(ast.fix_missing_locations(tree))


def _file_path(repo, relative):
    path = repo
    for part in PurePosixPath(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("symlink_source_path")
    if not path.resolve().is_relative_to(repo):
        raise ValueError("source_outside_repo")
    return path


def run_mutation_gate(repo: Path, base: str, head: str, test_cmd: list[str], *,
                      timeout_s: float = 120.0, max_mutants: int = 200) -> dict:
    summary = {
        "ok": False, "mutants": 0, "killed": 0,
        "survived": [], "crashed": [], "files": [],
    }
    try:
        if (not isinstance(test_cmd, list) or not test_cmd
                or any(not isinstance(arg, str) or "\x00" in arg for arg in test_cmd)
                or not test_cmd[0]):
            raise ValueError("invalid_test_cmd")
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError("invalid_timeout_s")
        if isinstance(max_mutants, bool) or not isinstance(max_mutants, int) or max_mutants < 1:
            raise ValueError("invalid_max_mutants")
        repo = Path(repo).resolve(strict=True)
        changed = changed_python_lines(repo, base, head)
        summary["files"] = sorted(changed)
        originals, sources, paths, targets = {}, {}, {}, []
        for relative in sorted(changed):
            path = _file_path(repo, relative)
            original = path.read_bytes()
            encoding, _ = tokenize.detect_encoding(io.BytesIO(original).readline)
            source = original.decode(encoding)
            paths[relative], originals[relative], sources[relative] = path, original, source
            targets.extend((relative, *target)
                           for target in find_guard_targets(source, changed[relative]))
        summary["mutants"] = len(targets)
        if len(targets) > max_mutants:
            return dict(summary, error="mutant_limit_exceeded")
        if not targets:
            return {
                "ok": True, "mutants": 0, "killed": 0,
                "survived": [], "crashed": [], "files": [],
            }
        # Require the requested HEAD and an unchanged tracked working tree.
        actual = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, shell=False,
        ).stdout.strip()
        requested = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", head + "^{commit}"],
            capture_output=True, text=True, check=True, shell=False,
        ).stdout.strip()
        clean = subprocess.run(
            ["git", "-C", str(repo), "diff", "--quiet", head, "--"],
            capture_output=True, text=True, shell=False,
        )
        if actual != requested or clean.returncode != 0:
            return dict(summary, error="checkout_not_at_unmodified_head")

        def clear_bytecode():
            for path in paths.values():
                cache = path.parent / "__pycache__"
                try:
                    entries = list(cache.iterdir())
                except FileNotFoundError:
                    continue
                for entry in entries:
                    if entry.name.startswith(path.stem) and entry.name.endswith(".pyc"):
                        entry.unlink(missing_ok=True)

        def run_tests():
            return subprocess.run(
                test_cmd, cwd=repo, capture_output=True, text=True,
                timeout=timeout_s, shell=False,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )

        clear_bytecode()
        try:
            baseline = run_tests()
        except subprocess.TimeoutExpired:
            return dict(summary, error="baseline_tests_failed", detail="timeout")
        if baseline.returncode != 0:
            return dict(summary, error="baseline_tests_failed")
        for relative, kind, line, column in targets:
            path = paths[relative]
            if path.read_bytes() != originals[relative]:
                raise ValueError("source_changed_during_gate")
            mutated = apply_mutation(sources[relative], kind, line, column)
            mutant = {
                "file": relative, "kind": kind, "line": line,
                "code": sources[relative].splitlines()[line - 1].strip()[:110],
            }
            try:
                path.write_bytes(mutated.encode("utf-8"))
                clear_bytecode()
                try:
                    proc = run_tests()
                except subprocess.TimeoutExpired:
                    summary["crashed"].append(dict(mutant, reason="timeout"))
                else:
                    if proc.returncode == 0:
                        summary["survived"].append(mutant)
                    elif _has_assertion_failure(proc.stdout, proc.stderr):
                        summary["killed"] += 1
                    else:
                        summary["crashed"].append(dict(
                            mutant,
                            reason="crash_without_assertion_failure",
                            returncode=proc.returncode,
                        ))
            finally:
                path.write_bytes(originals[relative])
                clear_bytecode()
        summary["ok"] = (not summary["survived"]) and (not summary["crashed"])
        return summary
    except (OSError, ValueError, SyntaxError, LookupError, subprocess.SubprocessError) as exc:
        return dict(summary, ok=False, error="mutation_gate_error", detail=str(exc))


def main(argv=None) -> int:
    import sys

    raw = list(sys.argv[1:] if argv is None else argv)
    if "--test-cmd" not in raw:
        print(json.dumps({"ok": False, "error": "invalid_arguments"}))
        return 1
    idx = raw.index("--test-cmd")
    command = raw[idx + 1:]
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        print(json.dumps({"ok": False, "error": "invalid_arguments"}))
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--timeout-s", type=float, default=120.0)
    parser.add_argument("--max-mutants", type=int, default=200)
    try:
        args = parser.parse_args(raw[:idx])
    except SystemExit as exc:
        if exc.code == 0:
            return 0
        print(json.dumps({"ok": False, "error": "invalid_arguments"}))
        return 1
    result = run_mutation_gate(
        args.repo, args.base, args.head, command,
        timeout_s=args.timeout_s, max_mutants=args.max_mutants,
    )
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
