# Copied from bt-ops rm/suite_compare.py at 3e0614e86e4e972bf5d601614d380139812f6c2f; keep in sync, do not fork logic.
"""Compare pytest's standard JUnit XML reports for two jobs/ trees."""

import argparse
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import suite_paths as P


def report(path):
    """Return outcome totals and red nodeids from one JUnit report."""
    root = ET.parse(path).getroot()
    cases = list(root.iter("testcase"))
    if not cases and root.tag not in ("testsuite", "testsuites"):
        raise ValueError("JUnit XML has no test suite")
    for suite in root.iter("testsuite"):
        if suite.get("tests") is not None and int(suite.get("tests")) != len(list(suite.iter("testcase"))):
            raise ValueError("JUnit XML balance mismatch between declared tests and outcomes")
    totals = dict(passed=0, failed=0, error=0, skipped=0)
    reds = set()
    for case in cases:
        kind = next((name for name in ("failure", "error", "skipped")
                     if case.find(name) is not None), "passed")
        kind = "failed" if kind == "failure" else kind
        totals[kind] += 1
        if kind in ("failed", "error"):
            collection = not case.get("file") and not case.get("classname")
            file = case.get("file") or (case.get("name", "") if collection else
                                        case.get("classname", "").replace(".", "/") + ".py")
            name = case.get("name", "")
            reds.add(file if collection or name == file else f"{file}::{name}")
    return totals, reds


def new_reds(base_xml, candidate_xml):
    return sorted(report(candidate_xml)[1] - report(base_xml)[1])


def compare(base_root, candidate_root, python=P.TEST_PYTHON):
    if python is None or not Path(python).is_file():
        raise ValueError("SOV_TEST_PYTHON is unset and OP/wf-current has no usable test interpreter")
    for root in (base_root, candidate_root):
        if not (root / "jobs").is_dir():
            raise ValueError(f"jobs directory missing: {root}")
    has_xdist = subprocess.run([python, "-c", "import xdist"], capture_output=True).returncode == 0
    has_timeout = subprocess.run([python, "-c", "import pytest_timeout"], capture_output=True).returncode == 0
    with tempfile.TemporaryDirectory(prefix="suite-compare-") as directory:
        scratch = Path(directory)
        xmls = []
        for label, root in (("base", base_root), ("candidate", candidate_root)):
            xml = scratch / f"{label}.xml"
            argv = [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rfE",
                    "--continue-on-collection-errors",
                    "jobs", f"--junitxml={xml}", f"--basetemp={scratch / label}"]
            if has_xdist:
                argv.extend(("-n", "8"))
            if has_timeout:
                argv.append("--timeout=60")
            result = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=900)
            if result.returncode not in (0, 1, 2) or not xml.is_file():
                raise RuntimeError(f"{label} pytest produced no usable report (exit {result.returncode}): "
                                   f"{result.stderr[-1000:]}")
            xmls.append(xml)
        base, candidate = (report(xml) for xml in xmls)
        additions = sorted(candidate[1] - base[1])
        print(f"base: {base[0]}")
        print(f"candidate: {candidate[0]}")
        print("new candidate reds:")
        for nodeid in additions:
            print(nodeid)
        return 1 if additions else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_root", type=Path)
    parser.add_argument("candidate_root", type=Path)
    parser.add_argument("--python", type=Path, default=P.TEST_PYTHON)
    args = parser.parse_args(argv)
    try:
        return compare(args.base_root.resolve(), args.candidate_root.resolve(), args.python)
    except (OSError, RuntimeError, ValueError, ET.ParseError) as exc:
        print(f"suite comparison failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
