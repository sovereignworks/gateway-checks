from dataclasses import replace
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from .pair import uv_invocation
from .targets import (
    CHECKS_ROOT,
    TargetConfigError,
    UvSettings,
    load_target,
    missing_explicit_package_entries,
    workspace_packages,
)


SOV_REPO = 'sovereignworks/sov'
PROVENANCE_NOTE = 'RM tick pair_stage.sh extras(), proven 11-03..11-24'

EXPECTED_SOV_EXTRAS = {
    'sov-jobs': ('store', 'native-v2', 'dev', 'postgres'),
    'sov-build': ('dev', 'server'),
    'sov-agent': ('dev', 'server'),
    'sov-agile': ('dev', 'server', 'mcp-test'),
    'sov-qual': ('test',),
    'sov-env': ('dev', 'server', 'lite'),
    'sov-works': ('test',),
}
EXPECTED_SOV_GROUPS = {
    'sov-log': ('dev',),
    'sov-secrets': ('dev',),
}
EXPECTED_SOV_WITH = {}
EXPECTED_SOV_UV_PACKAGE = {
    'sov-works': 'sovereignworks',
    'sov-works-site': 'sov-common',
}


def contains_subsequence(items, sub):
    width = len(sub)
    return any(items[index:index + width] == sub for index in range(len(items) - width + 1))


def fake_uv_workspace(tmp):
    root = Path(tmp).resolve()
    checkout = root / 'checkout'
    checkout.mkdir()
    (checkout / 'pyproject.toml').write_text('[project]\nname = "sov"\n', encoding='utf-8')
    (checkout / 'uv.lock').write_text('version = 1\n', encoding='utf-8')
    uv_bin = root / 'uv'
    uv_bin.write_text('#!/bin/sh\n', encoding='utf-8')
    uv_bin.chmod(0o755)
    uv_python = root / 'python3'
    uv_python.write_text('#!/bin/sh\n', encoding='utf-8')
    uv_python.chmod(0o755)
    cache_dir = root / 'uv-cache'
    cache_dir.mkdir()
    uv = UvSettings(bin=uv_bin, cache_dir=cache_dir, python=uv_python)
    return checkout, uv


def write_synthetic_target(tmp, packages_toml, repo='sovereignworks/demo'):
    checks_root = Path(tmp).resolve() / 'checks-root'
    key = repo.lower().replace('/', '__')
    config_path = checks_root / 'repos' / f'{key}.toml'
    config_path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        '[test]\n'
        'command = ["python3", "-I", "-B", "{checks}/pytest_junit.py", "{junit}"]\n'
        'paths = ["packages/*/tests/**/test_*.py"]\n'
        'plugins = []\n\n'
        '[test.uv]\n'
        'enabled = true\n'
        'bin = "/usr/local/bin/uv"\n'
        'cache_dir = "/opt/gateway/uv-cache"\n'
        'python = "/usr/bin/python3"\n\n'
        f'{packages_toml}\n'
        '[protected]\n'
        'paths = []\n\n'
        '[runner]\n'
        'label = "gateway"\n\n'
        '[approvals]\n'
        f'dir = "approvals/{key}"\n'
    )
    config_path.write_text(body, encoding='utf-8')
    return checks_root, repo


class SovConfigTests(unittest.TestCase):
    def test_sov_agent_uv_invocation_has_server_extra_and_no_with_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout, uv = fake_uv_workspace(tmp)
            config = replace(load_target(SOV_REPO), uv=uv)
            cwd, argv, _ = uv_invocation(checkout, checkout / 'packages' / 'sov-agent', config)
            self.assertEqual(cwd, checkout)
            self.assertIn('--offline', argv)
            self.assertIn('--frozen', argv)
            self.assertNotIn('--with', argv)
            self.assertTrue(
                contains_subsequence(
                    argv,
                    [
                        '--package', 'sov-agent',
                        '--extra', 'dev',
                        '--extra', 'server',
                    ],
                ),
                f'unexpected uv argv for sov-agent: {argv!r}',
            )

    def test_sov_config_declares_no_uv_with(self):
        target = load_target(SOV_REPO)
        for name, settings in target.packages.items():
            with self.subTest(package=name):
                self.assertFalse(
                    settings.uv_with,
                    f'{name} must declare test dependencies in extras because a --with '
                    'overlay fails the pytest_junit uv-project-environment guard',
                )

    def test_sov_mapped_packages_uv_invocations(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout, uv = fake_uv_workspace(tmp)
            config = replace(load_target(SOV_REPO), uv=uv)
            self.assertIsNotNone(config.packages)
            for name, settings in config.packages.items():
                with self.subTest(package=name):
                    expected_extras = EXPECTED_SOV_EXTRAS.get(name, ('dev',))
                    expected_groups = EXPECTED_SOV_GROUPS.get(name, ())
                    expected_with = EXPECTED_SOV_WITH.get(name, ())
                    expected_uv_pkg = EXPECTED_SOV_UV_PACKAGE.get(name, name)
                    self.assertEqual(settings.uv_extras, expected_extras)
                    self.assertEqual(settings.uv_groups, expected_groups)
                    self.assertEqual(settings.uv_with, expected_with)
                    self.assertEqual(settings.uv_package, expected_uv_pkg)

                    _, argv, _ = uv_invocation(checkout, checkout / 'packages' / name, config)
                    expected_flags = ['--package', expected_uv_pkg]
                    for extra in expected_extras:
                        expected_flags.extend(('--extra', extra))
                    for group in expected_groups:
                        expected_flags.extend(('--group', group))
                    for dep in expected_with:
                        expected_flags.extend(('--with', dep))
                    self.assertTrue(
                        contains_subsequence(argv, expected_flags),
                        f'unexpected uv argv for {name}: {argv!r}',
                    )

    def test_invalid_uv_with_refused_at_load(self):
        invalid_entries = [
            '["croniter>=1.0"]',
            '["--index-url"]',
            '["-r"]',
            '["git+https://example.invalid/pkg.git"]',
            '["croniter[tz]"]',
            '["../croniter"]',
            '["foo/bar"]',
            '[""]',
            '["croniter "]',
            '"croniter"',
            '[123]',
        ]
        for raw_value in invalid_entries:
            with self.subTest(uv_with=raw_value), tempfile.TemporaryDirectory() as tmp:
                packages_toml = (
                    '[test.packages."sov-agent"]\n'
                    'uv_extras = ["dev"]\n'
                    f'uv_with = {raw_value}\n'
                )
                checks_root, repo = write_synthetic_target(tmp, packages_toml)
                with patch('checks.targets.CHECKS_ROOT', checks_root):
                    with self.assertRaises(TargetConfigError):
                        load_target(repo)

    def test_valid_uv_with_accepted_at_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            packages_toml = (
                '[test.packages."sov-agent"]\n'
                'uv_extras = ["dev"]\n'
                'uv_with = ["croniter", "typing_extensions", "zope.interface"]\n'
            )
            checks_root, repo = write_synthetic_target(tmp, packages_toml)
            with patch('checks.targets.CHECKS_ROOT', checks_root):
                target = load_target(repo)
            self.assertEqual(
                target.packages['sov-agent'].uv_with,
                ('croniter', 'typing_extensions', 'zope.interface'),
            )

    def test_sov_toml_has_provenance_comment_and_no_silent_defaults(self):
        toml_path = CHECKS_ROOT / 'repos' / 'sovereignworks__sov.toml'
        raw_text = toml_path.read_text(encoding='utf-8')
        self.assertIn(PROVENANCE_NOTE, raw_text)

        record = tomllib.loads(raw_text)
        raw_packages = record['test']['packages']
        self.assertTrue(raw_packages)
        for name, table in raw_packages.items():
            with self.subTest(package=name):
                self.assertTrue(
                    'uv_extras' in table or 'uv_groups' in table,
                    f'{name} must explicitly set uv_extras or uv_groups',
                )

        target = load_target(SOV_REPO)
        self.assertEqual(missing_explicit_package_entries(target), {})

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            for name in raw_packages:
                pkg_dir = workspace / 'packages' / name
                pkg_dir.mkdir(parents=True)
                (pkg_dir / 'pyproject.toml').write_text(
                    f'[project]\nname = "{name}"\n',
                    encoding='utf-8',
                )
            self.assertEqual(missing_explicit_package_entries(target, workspace), {})

            extra_pkg = workspace / 'packages' / 'sov-unlisted'
            extra_pkg.mkdir(parents=True)
            (extra_pkg / 'pyproject.toml').write_text(
                '[project]\nname = "sov-unlisted"\n',
                encoding='utf-8',
            )
            self.assertEqual(
                missing_explicit_package_entries(target, workspace),
                {'sov-unlisted': 'missing [test.packages."sov-unlisted"] table'},
            )

    def test_missing_explicit_package_entries_detects_silent_defaults_and_missing_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            packages_toml = (
                '[test.packages."pkg-extras"]\n'
                'uv_extras = ["dev"]\n\n'
                '[test.packages."pkg-groups"]\n'
                'uv_groups = ["dev"]\n\n'
                '[test.packages."pkg-empty-explicit"]\n'
                'uv_extras = []\n\n'
                '[test.packages."pkg-silent"]\n'
                'testpaths = ["tests"]\n\n'
                '[test.packages."pkg-with-only"]\n'
                'uv_with = ["croniter"]\n'
            )
            checks_root, repo = write_synthetic_target(tmp, packages_toml)
            with patch('checks.targets.CHECKS_ROOT', checks_root):
                target = load_target(repo)

            self.assertEqual(
                missing_explicit_package_entries(target),
                {
                    'pkg-silent': 'missing explicit uv_extras or uv_groups',
                    'pkg-with-only': 'missing explicit uv_extras or uv_groups',
                },
            )

            workspace = Path(tmp).resolve() / 'workspace'
            for name in ('pkg-extras', 'pkg-groups', 'pkg-silent', 'pkg-unlisted'):
                pkg_dir = workspace / 'packages' / name
                pkg_dir.mkdir(parents=True)
                (pkg_dir / 'pyproject.toml').write_text(
                    f'[project]\nname = "{name}"\n',
                    encoding='utf-8',
                )
            non_project = workspace / 'packages' / 'tooling-only'
            non_project.mkdir(parents=True)
            (non_project / 'pyproject.toml').write_text('[tool.ruff]\nline-length = 100\n', encoding='utf-8')
            docs_only = workspace / 'packages' / 'docs-only'
            docs_only.mkdir(parents=True)
            (docs_only / 'README.md').write_text('# docs\n', encoding='utf-8')

            self.assertEqual(
                workspace_packages(workspace),
                ('pkg-extras', 'pkg-groups', 'pkg-silent', 'pkg-unlisted'),
            )
            self.assertEqual(
                missing_explicit_package_entries(target, workspace),
                {
                    'pkg-silent': 'missing explicit uv_extras or uv_groups',
                    'pkg-unlisted': 'missing [test.packages."pkg-unlisted"] table',
                    'pkg-with-only': 'missing explicit uv_extras or uv_groups',
                },
            )

    def test_missing_explicit_package_entries_rejects_nonexistent_workspace(self):
        target = load_target(SOV_REPO)
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp).resolve() / 'does-not-exist'
            with self.assertRaises(TargetConfigError):
                missing_explicit_package_entries(target, missing_dir)


if __name__ == '__main__':
    unittest.main()
