# Copied from bt-ops jobs/bt_import_record.py at 3e0614e86e4e972bf5d601614d380139812f6c2f; keep in sync, do not fork logic.
"""Pytest plugin and script helper: record actual module origins for the bt test judge."""
import json
import os
import sys
import sysconfig
from pathlib import Path


def record():
    target = os.environ.get("BT_IMPORT_RECORD")
    if not target:
        return
    modules = []
    for name, module in tuple(sys.modules.items()):
        if module is None:
            continue
        spec = getattr(module, "__spec__", None)
        paths = []
        for value in (getattr(spec, "origin", None), getattr(module, "__file__", None)):
            if isinstance(value, str) and value not in ("built-in", "frozen") and value not in paths:
                paths.append(value)
        for value in getattr(module, "__path__", ()):
            if isinstance(value, str) and value not in paths:
                paths.append(value)
        modules.append({"name": name, "paths": paths,
                        "origin": getattr(spec, "origin", None), "file": getattr(module, "__file__", None)})
    stdlib = [sysconfig.get_path("stdlib"), sysconfig.get_path("platstdlib")]
    if os.name == "posix":
        stdlib.append(f"/usr/lib/python{sys.version_info.major}.{sys.version_info.minor}")
        stdlib.append(f"/etc/python{sys.version_info.major}.{sys.version_info.minor}")
    Path(target).write_text(json.dumps({"prefix": sys.prefix, "base_prefix": sys.base_prefix, "stdlib": stdlib,
                                        "runner": sys.argv[0], "modules": modules}), encoding="utf-8")


def pytest_unconfigure(config):
    record()


if __name__ == "__main__":
    import runpy
    try:
        sys.argv = sys.argv[1:]
        runpy.run_path(sys.argv[0], run_name="__main__")
    finally:
        record()
