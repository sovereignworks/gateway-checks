# Copied from bt-ops jobs/bt_gate.py at 3e0614e86e4e972bf5d601614d380139812f6c2f; keep in sync, do not fork logic.
import os
import re
import subprocess

GATE_CLONE = '.'
ASKPASS = '/bin/false'


def patch_id(base, tip):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS=ASKPASS)
    diff = subprocess.run(["git", "-c", "core.autocrlf=false", "diff", base, tip],
                          cwd=str(GATE_CLONE), capture_output=True, env=env, timeout=300).stdout
    p = subprocess.run(["git", "-c", "core.autocrlf=false", "patch-id", "--stable"],
                       cwd=str(GATE_CLONE), input=diff, capture_output=True, env=env, timeout=120)
    try:
        pid = (p.stdout.split() or [b""])[0].decode("ascii")
    except UnicodeDecodeError:
        raise RuntimeError("no patch id") from None
    if not re.fullmatch(r"[0-9a-f]{40}", pid):
        raise RuntimeError("no patch id")
    return pid
