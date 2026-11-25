# Copied from bt-ops jobs/test_judge.py at 3e0614e86e4e972bf5d601614d380139812f6c2f; keep in sync, do not fork logic.
"""One test-file judge shared by the bt-ops gate and deployed first use."""
import os
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple


class Judgment(NamedTuple):
    status: str
    reason: str


_ENV_ERROR = re.compile(
    r"(?m)^(?:E\s+|INTERNALERROR\s+)?(?:ModuleNotFoundError|ImportError):"
    r"|^ImportError while importing test module"
    r"|^[^\n]*: No module named pytest(?:\s|$)"
    r"|^pytest: command not found$",
    re.I,
)
_EXIT_ZERO = re.compile(r"INTERNALERROR[^\n]*SystemExit:\s*0\b|INTERNALERROR[\s\S]*?SystemExit:\s*0\b")
_IMPORT_DIRS = ("", "rm", "jobs", "helm")
_PYTEST_WITH_RECORDER = (
    "import importlib.util, sys; "
    "spec = importlib.util.spec_from_file_location('bt_trusted_import_record', sys.argv[1]); "
    "plugin = importlib.util.module_from_spec(spec); spec.loader.exec_module(plugin); "
    "import pytest; sys.exit(pytest.main(sys.argv[2:], plugins=[plugin]))"
)
_SCRIPT_WITH_RECORDER = (
    "import runpy, sys; sys.argv = sys.argv[1:]; "
    "runpy.run_path(sys.argv[0], run_name='__main__')"
)


def _inside(path, folder):
    try:
        a, b = (os.path.normcase(os.path.realpath(str(p))) for p in (path, folder))
        return os.path.commonpath((a, b)) == b
    except (OSError, ValueError, TypeError):
        return False


def _could_shadow(name, root):
    """Check importable names directly in a checkout root; fail closed on unreadable roots."""
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.name == name and entry.is_dir():
                return True
            if entry.is_file() and (entry.name == name + ".py" or
                                    (entry.name.startswith(name + ".") and
                                     entry.name.endswith((".pyd", ".so")))):
                return True
    return False


def _checkout_shadow(name, root, *, required=False):
    for rel in _IMPORT_DIRS:
        try:
            if _could_shadow(name, root / rel):
                return True
        except FileNotFoundError:
            if required and not rel:
                raise
    return False


def _check_record(record, root, path):
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        if not isinstance(data["modules"], list) or not data["modules"] or not data["prefix"] or not data["base_prefix"]:
            raise ValueError("incomplete import record")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return Judgment("UNVERIFIED", f"{path}: missing or unreadable import record: {type(exc).__name__}")
    trusted = (data["prefix"], data["base_prefix"], *(p for p in data.get("stdlib", ()) if p))
    root = Path(root)
    skipped_pathless = []

    def usable_paths(paths):
        return [p for p in paths if isinstance(p, str) and p and p not in ("built-in", "frozen") and
                (Path(p).exists() or re.match(r"^[A-Za-z]:[/\\]", p))]

    for module in data["modules"]:
        try:
            name = module["name"]
            paths = module["paths"]
            if not isinstance(name, str) or not isinstance(paths, list):
                raise ValueError("bad module entry")
        except (KeyError, TypeError, ValueError):
            return Judgment("UNVERIFIED", f"{path}: unreadable import record entry")
        if name == "__main__" and any(
            os.path.normcase(os.path.realpath(p)) in {
                os.path.normcase(os.path.realpath(data.get("runner", ""))),
                os.path.normcase(os.path.realpath(Path(__file__).with_name("bt_import_record.py"))),
            } for p in paths
        ):
            continue
        usable = usable_paths(paths)
        if not usable:
            if name == "__main__" and data.get("runner") == "-c" and not paths:
                continue
            # These stdlib names are class or table aliases in sys.modules, not modules.
            if name in ("typing.io", "typing.re", "pyexpat.errors", "pyexpat.model") and not paths:
                continue
            if module.get("origin") in ("built-in", "frozen") or name in sys.builtin_module_names:
                continue
            if not any(isinstance(p, str) and p for p in paths):
                ancestor = name.rpartition(".")[0]
                trusted_ancestor = False
                while ancestor:
                    ancestor_paths = [p for entry in data["modules"] if isinstance(entry, dict) and
                                      entry.get("name") == ancestor and isinstance(entry.get("paths"), list)
                                      for p in usable_paths(entry["paths"])]
                    if ancestor_paths:
                        trusted_ancestor = all(any(_inside(p, folder) for folder in trusted)
                                               for p in ancestor_paths)
                        break
                    ancestor = ancestor.rpartition(".")[0]
                if trusted_ancestor:
                    continue
                if "." not in name:
                    # Top-level Cython runtime modules can have no origin. Only skip
                    # one when it cannot resolve to code in a checkout root.
                    outside_roots = (root.parent / "bt", root.parent / "monorepo")
                    if os.name == "nt":
                        outside_roots += (Path("C:/Users/markc/bt"), Path(r"C:\Users\markc\bt"))
                    try:
                        shadows = _checkout_shadow(name, root, required=True)
                        for outside in outside_roots:
                            if _checkout_shadow(name, outside):
                                shadows = True
                    except OSError:
                        shadows = True
                    if not shadows:
                        skipped_pathless.append(name)
                        continue
                return Judgment("UNVERIFIED", f"{path}: unresolved import {name} has no file or package path")
            top = name.split(".", 1)[0]
            if (root / (top + ".py")).exists() or (root / top).is_dir():
                return Judgment("UNVERIFIED", f"{path}: unresolved import {name} shadows test tree")
            continue
        for origin in usable:
            if name == "bt_import_record" and os.path.normcase(os.path.realpath(origin)) == os.path.normcase(os.path.realpath(Path(__file__).with_name("bt_import_record.py"))):
                continue
            if any(_inside(origin, folder) for folder in trusted) or _inside(origin, root):
                continue
            return Judgment("UNVERIFIED", f"{path}: outside import {name} from {origin}")
    return Judgment("PASS", ", ".join(f"skipped pathless: {name}" for name in skipped_pathless)) if skipped_pathless else None


def judge(root, path, *, env=None):
    """Run a file from root with pytest, then as a script for collection/script cases."""
    root = Path(root)
    recorder = Path(__file__).resolve().with_name("bt_import_record.py")
    if not recorder.is_file():
        return Judgment("UNVERIFIED", f"{path}: trusted import recorder missing: {recorder}")
    try:
        output = Path(tempfile.mkdtemp(prefix="bt-test-out-"))
    except OSError as exc:
        return Judgment("UNVERIFIED", f"{path}: {type(exc).__name__}: {exc}")
    e = dict(os.environ, **(env or {}))
    prefix = os.pathsep.join([*(str(root / p) for p in _IMPORT_DIRS), str(Path(__file__).resolve().parent)])
    e["PYTHONPATH"] = prefix + os.pathsep + e.get("PYTHONPATH", "")
    e.update(SOV_HELM_WATCH=str(output / "watch.log"), SOV_WF_WATCH=str(output / "watch.log"),
             SOV_HELM_RUNNER_WATCH=str(output / "runner.log"), SOV_OP=str(output / "op"),
             SOV_WF_WINDOW_PREP=str(output / "wp"), PYTHONDONTWRITEBYTECODE="1",
             BT_IMPORT_RECORD=str(output / "imports.json"), SOV_TEST_SINKS_OFF="1")
    folder = (root / path).parent
    name = Path(path).name
    try:
        p = subprocess.run([sys.executable, "-c", _PYTEST_WITH_RECORDER, str(recorder), "-q", "-p", "no:cacheprovider", name,
                            f"--basetemp={output / 'pytest'}"],
                           cwd=str(folder), capture_output=True, text=True, timeout=900, env=e)
        out = p.stdout + p.stderr
        checked = _check_record(output / "imports.json", root, path)
        if checked and checked.status != "PASS":
            return checked
        detail = f"; {checked.reason}" if checked else ""
        if _ENV_ERROR.search(out):
            return Judgment("UNVERIFIED", f"{path}: import/environment error{detail}")
        if p.returncode == 0:
            return Judgment("PASS", f"pytest passed{detail}")
        if p.returncode == 1:
            return Judgment("RED", f"pytest rc 1: {path}{detail}")
        script = p.returncode in (2, 4, 5) or (p.returncode == 3 and bool(_EXIT_ZERO.search(out)))
        if not script:
            return Judgment("RED", f"pytest rc {p.returncode}: {path}{detail}")
        (output / "imports.json").unlink(missing_ok=True)
        p = subprocess.run([sys.executable, "-c", _SCRIPT_WITH_RECORDER, str(recorder), name], cwd=str(folder), capture_output=True, text=True, timeout=900, env=e)
        checked = _check_record(output / "imports.json", root, path)
        if checked and checked.status != "PASS":
            return checked
        detail = f"; {checked.reason}" if checked else ""
        if _ENV_ERROR.search(p.stdout + p.stderr):
            return Judgment("UNVERIFIED", f"{path}: import/environment error{detail}")
        return Judgment("PASS", f"script passed{detail}") if p.returncode == 0 else Judgment("RED", f"script rc {p.returncode}: {path}{detail}")
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        return Judgment("UNVERIFIED", f"{path}: {type(exc).__name__}: {exc}")


def compare(new, old):
    """Classify a new result against the previous SHA; old=None means a new file."""
    if new.status == "UNVERIFIED" or (old is not None and old.status == "UNVERIFIED"):
        return Judgment("UNVERIFIED", new.reason if new.status == "UNVERIFIED" else old.reason)
    if new.status != "RED":
        return Judgment("PASS", new.reason)
    if old is not None and old.status == "RED":
        return Judgment("PRE-EXISTING", new.reason)
    return Judgment("NEW RED", new.reason)


def compare_file(new_root, old_root, path, *, new=None):
    """Compare one file in two SHA checkouts, running the old copy only for a new red."""
    new = new if new is not None else judge(new_root, path)
    old = judge(old_root, path) if new.status == "RED" and old_root is not None and (Path(old_root) / path).exists() else None
    return compare(new, old)
