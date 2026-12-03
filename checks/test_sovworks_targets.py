"""Tests for SovWorks target configuration and default protections."""
import unittest

from checks.targets import CHECKS_ROOT, TargetConfigError, load_target

REPOS = ("sov-agent", "sov-agile", "sov-console")
EXPECTED_COMMAND = (
    "python3", "-I", "-B", "-W", "error",
    "{checks}/unittest_junit.py", "{junit}",
)
PROTECTED_PATHS = (
    "uv.lock", "uv.toml", ".python-version", ".python-versions",
    "requirements.txt", "requirements-dev.txt", "dev-requirements.txt",
    "requirements/base.txt", "constraints.txt", "requirements.in",
    "setup.py", "setup.cfg", "poetry.lock", "Pipfile", "Pipfile.lock",
    "package.json", "package-lock.json", "npm-shrinkwrap.json", ".npmrc",
    "yarn.lock", ".yarnrc.yml", "pnpm-lock.yaml",
    "Makefile", "noxfile.py", "Dockerfile", "Dockerfile.prod",
    "action.yml", "scripts/build.sh",
    ".sov-qa/approved-behaviour-changes", "pkg/.sov-qa/x", ".Sov-QA/x",
    "rules/sec.yml", "pkg/rules/sec.yml",
    "conftest.py", "pytest.ini", "tox.ini", "pyproject.toml",
    ".github/workflows/ci.yml", "CODEOWNERS", "docs/CODEOWNERS",
)
CASE_PROTECTED_PATHS = (
    ".Sov-QA/approved-behaviour-changes", "pkg/.Sov-QA/x", ".SOV-QA/x",
    "RULES/x.yml", "pkg/RULES/x.yml", "pkg/Rules/sec.yml",
)
CASE_VARIANT_PATHS = (
    "UV.TOML", "pkg/UV.TOML", ".PYTHON-VERSION", "pkg/.PYTHON-VERSIONS",
    "REQUIREMENTS/BASE.TXT", "pkg/DEV-REQUIREMENTS.TXT",
    "SETUP.PY", "pkg/SETUP.CFG", "PIPFILE.LOCK", "pkg/PIPFILE",
    "MAKEFILE", "pkg/MAKEFILE", "DOCKERFILE.PROD", "pkg/DOCKERFILE",
    "ACTION.YML", "pkg/ACTION.YAML",
    "SCRIPTS/CI/BUILD.SH", "pkg/SCRIPTS/CI/BUILD.SH",
    "CONFTEST.PY", "PYTEST.INI", "TOX.INI", "PYPROJECT.TOML",
    "PKG.DIST-INFO/METADATA", "PKG.EGG-INFO/PKG-INFO",
    ".GITHUB/WORKFLOWS/CI.YML", "CODEOWNERS",
    "UV.LOCK", "CONSTRAINTS-PROD.TXT", "REQUIREMENTS-DEV.IN", "POETRY.LOCK",
    "NPM-SHRINKWRAP.JSON", ".NPMRC", "YARN.LOCK", ".YARNRC.YML",
    "PNPM-LOCK.YAML", "NOXFILE.PY",
)
RECURSIVE_PROTECTED_PATHS = (
    "scripts/ci/build.sh", "pkg/scripts/ci/build.sh",
    ".sov-qa/nested/file", "pkg/.Sov-QA/nested/file",
    "rules/nested/sec.yml", "pkg/RULES/nested/sec.yml",
)
PACKAGE_JSON_PATHS = (
    "package-custom.json", "ui/package-custom.json",
    "PACKAGE-CUSTOM.JSON", "ui/PACKAGE-CUSTOM.JSON",
)
UNPROTECTED_PATHS = (
    "sov_agent_lite/router.py", "tests/test_router.py",
    "tests/unit/test_x.py", "README.md",
)


class SovWorksTargetsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.targets = {
            name: load_target(f"sovereignworks/{name}") for name in REPOS
        }
        cls.targets["gateway-sandbox"] = load_target(
            "sovereignworks/gateway-sandbox"
        )

    def test_sovworks_repos_load_cleanly(self):
        for name in REPOS:
            with self.subTest(repo=name):
                target = self.targets[name]
                self.assertEqual(target.command, EXPECTED_COMMAND)
                self.assertEqual(target.test_paths, ("tests/**/test_*.py",))
                self.assertEqual(target.select, "all")
                self.assertEqual(target.runner_label, "gateway")
                self.assertEqual(
                    target.approvals_dir,
                    f"approvals/sovereignworks__{name}",
                )

    def test_protected_paths_at_root_and_nested(self):
        for label, target in self.targets.items():
            for path in PROTECTED_PATHS:
                for candidate in (path, f"pkg/{path}", f"ui/{path}"):
                    with self.subTest(repo=label, path=candidate):
                        self.assertIs(target.is_protected(candidate), True)

    def test_protected_case_variants(self):
        for label, target in self.targets.items():
            for candidate in CASE_PROTECTED_PATHS:
                with self.subTest(repo=label, path=candidate):
                    self.assertIs(target.is_protected(candidate), True)

    @staticmethod
    def _expand_nested(paths):
        for candidate in paths:
            yield candidate
            if candidate.startswith("pkg/"):
                yield f"ui/{candidate[4:]}"
            elif candidate.startswith("ui/"):
                yield f"pkg/{candidate[3:]}"
            else:
                yield f"pkg/{candidate}"
                yield f"ui/{candidate}"

    def test_protected_case_variants_all_families(self):
        for label, target in self.targets.items():
            for path in self._expand_nested(CASE_VARIANT_PATHS):
                with self.subTest(repo=label, path=path):
                    self.assertIs(target.is_protected(path), True)

    def test_protected_recursive_descendants(self):
        for label, target in self.targets.items():
            for path in self._expand_nested(RECURSIVE_PROTECTED_PATHS):
                with self.subTest(repo=label, path=path):
                    self.assertIs(target.is_protected(path), True)

    def test_protected_package_json_variants(self):
        for label, target in self.targets.items():
            for path in self._expand_nested(PACKAGE_JSON_PATHS):
                with self.subTest(repo=label, path=path):
                    self.assertIs(target.is_protected(path), True)

    def test_normal_files_are_not_protected(self):
        for label, target in self.targets.items():
            for candidate in UNPROTECTED_PATHS:
                with self.subTest(repo=label, path=candidate):
                    self.assertIs(target.is_protected(candidate), False)

    def test_sov_qa_is_not_configured(self):
        config = CHECKS_ROOT / "repos/sovereignworks__sov-qa.toml"
        self.assertFalse(config.exists())
        with self.assertRaises(TargetConfigError) as raised:
            load_target("sovereignworks/sov-qa")
        self.assertIn("missing trusted config", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
