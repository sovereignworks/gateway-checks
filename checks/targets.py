"""Target repositories accepted by the required Gateway workflow."""
import sys


SANDBOX_REPO = 'sovereignworks/gateway-sandbox'
SOV_REPO = 'sovereignworks/sov'
ALLOWED_TARGETS = frozenset((SANDBOX_REPO, SOV_REPO))


def check_target(repo):
    if repo in ALLOWED_TARGETS:
        return True
    print(f'Gateway target repository is not allowlisted: {repo!r}', file=sys.stderr)
    return False


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print('usage: targets.py OWNER/REPO', file=sys.stderr)
        raise SystemExit(1)
    raise SystemExit(0 if check_target(sys.argv[1]) else 1)
