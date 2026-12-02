"""Target policy regression tests."""
import unittest

from checks.targets import TargetConfigError, load_target


REPOS = ('sov-agent', 'sov-agile', 'sov-console')
PROTECTED_PATHS = (
    '.github/workflows/ci.yml',
    '.sov-qa/approved-behaviour-changes',
    'rules/x.yml',
    'CODEOWNERS',
    'docs/CODEOWNERS',
    'pyproject.toml',
    'pkg/pyproject.toml',
    'uv.lock',
    'pkg/uv.lock',
    'requirements.txt',
    'pkg/requirements.txt',
    'requirements-dev.txt',
    'package.json',
    'ui/package-lock.json',
)


class SovworksTargetsTests(unittest.TestCase):
    def test_target_settings(self):
        for repo in REPOS:
            with self.subTest(repo=repo):
                target = load_target(f'sovereignworks/{repo}')
                self.assertEqual(target.runner_label, 'gateway')
                self.assertEqual(
                    target.approvals_dir,
                    f'approvals/sovereignworks__{repo}',
                )

    def test_protected_paths(self):
        for repo in REPOS:
            with self.subTest(repo=repo):
                target = load_target(f'sovereignworks/{repo}')
                for path in PROTECTED_PATHS:
                    with self.subTest(path=path):
                        self.assertIs(target.is_protected(path), True)

    def test_sov_qa_remains_human_only(self):
        with self.assertRaises(TargetConfigError):
            load_target('sovereignworks/sov-qa')


if __name__ == '__main__':
    unittest.main()
