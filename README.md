# Gateway checks

The required workflow serves repositories configured at the pinned gateway-checks commit. Analyse and pair validate the full GitHub repository name and load its config before fetching the target. Analyse requires approval for test edits and protected-path edits. It checks the approval against the full stable patch ID. The rollback exception requires the `rollback` label, the `sov-writer[bot]` author, and a patch ID matching the inverse of exactly one first-parent main commit in the target repository.

## Onboard a repository

Add `repos/<owner>__<name>.toml` in a reviewed PR to this repository and include that commit in the required-workflow pin. Use the lowercase owner and repository name. This single file onboards the repository without a workflow edit.

- `test.command` is an argv array with exactly one `{junit}` placeholder for the Gateway result stream. Use `{checks}` to reference a test adapter in the pinned checks checkout.
- `test.plugins` lists the Python modules to load from the runner environment with `-p`. The pytest adapter disables plugin autoloading and clears `PYTEST_ADDOPTS` and `PYTEST_PLUGINS`.
- `test.ini_options` supplies `asyncio_mode`, `markers`, `filterwarnings`, and `pythonpath` for a temporary pytest INI. Relative `pythonpath` entries are relative to the target checkout. Gateway ignores repo-level `testpaths` and refuses other keys.
- `test.paths` selects the test files when the command expects an explicit selection. Pair matches these globs against the files tracked at each checked SHA and passes that revision's list as JSON in `GATEWAY_SELECTED_TESTS`.
- `test.select` defaults to `"all"`. The sov config uses `"changed-packages"` to run the same package selection on both revisions from the base-to-head diff: it selects each changed directory under `packages/` plus its direct and transitive dependents from the base commit's workspace dependency graph (covering `[project].dependencies`, `[project.optional-dependencies]`, and `[dependency-groups]`). It falls back to selecting all packages when the diff is empty, when any changed file outside `packages/<pkg>/...` is not matched by `test.no_test_paths`, when the base workspace dependency graph cannot be read, or when the computed package selection matches no tracked test files on either side for a non-empty code diff.
- `test.no_test_paths` lists repository-relative globs for non-code paths exempted from package test selection under `test.select = "changed-packages"` (for sov: `["**/*.md", "docs/**"]`). When every changed file matches `test.no_test_paths`, pair skips running tests and passes with `no tests needed: docs-only`. When a diff mixes `test.no_test_paths` files with code changes, the exempted paths are ignored during package selection.
- `protected.paths` lists additional repository-relative globs that require approval. Use `*` within a path component and `**` to match zero or more components.
- `runner.label` records the repository's required runner label. The workflow currently dispatches jobs to `[self-hosted, gateway]`.
- `approvals.dir` is `approvals/<owner>__<name>` for newly onboarded repositories. See [Test-edit approvals](approvals/README.md).

The trusted per-repo TOML in gateway-checks holds `test.command`, `test.plugins`, and `test.ini_options`. These settings are protected as long as agents cannot push to gateway-checks. The workflow loads its check scripts, path rules, and approvals from the same pinned checks checkout. It uses the target checkout for the code and tests under evaluation.

Pytest monorepos can opt into one process per selected package with `[test.packages."<name>"]` in the trusted TOML, where `<name>` is a directory under `packages/`. Pair starts pytest in that directory with a generated INI. Packages inherit repo-wide settings and default to `testpaths = ["tests"]`. The package table can override `testpaths`, `pythonpath`, `markers`, `timeout`, and `timeout_method`, and can supply package-relative `deselect` node IDs and additional runner `plugins`. Package `testpaths` and `pythonpath` entries are relative to the package directory. `test.paths` still determines the explicit file selection. Pair validates and merges the package results into one JUnit report for each side.

The Gateway runner needs Python 3.11 or newer. For `sovereignworks/sov`, each base and candidate side has up to 900 seconds across all packages. The check runs the selected files from `packages/*/tests` and `packages/sov-jobs/sov_jobs/tests`.

With `[test.uv]` enabled, the `gh-runner-1` image supplies the pinned uv binary and a cache pre-filled from a pinned sov commit. Pair uses the trusted absolute `bin` and `cache_dir` to sync a temporary environment per package with `uv run --offline --frozen`. The trusted package table specifies `uv_extras` and `uv_groups`. `uv_package` defaults to the table name for workspace runs, and `uv_project = "standalone"` runs uv from the package directory with its own lockfile. Missing cache contents fail the package check. Changes to any sov `uv.lock` or `pyproject.toml` are protected and require rebuilding the runner image at a new pinned sov SHA.

## Protected defaults

Every configured repository gets the following protection in addition to its own `protected.paths`. The defaults cannot be switched off. Analyse requires approval in the repository's configured `approvals.dir` for edits to these paths under the same rules as `protected.paths`.

- Pytest configuration and fixtures matching `**/conftest.py`, `**/pytest.ini`, `**/tox.ini`, `**/setup.cfg`, and `**/pyproject.toml`.
- Package metadata under `**/*.dist-info/**` and `**/*.egg-info/**` (matched case-insensitively). Before either package test run, pair refuses tracked metadata in either checkout and names the paths. It permits untracked metadata generated by the uv build.
- GitHub configuration under `.github/**` and ownership files matching `**/CODEOWNERS`.
- Files other than test modules under directory globs in `test.helper_dirs`. For sov this covers helpers under `packages/*/tests/**`.
- Deploy paths listed in `protected.deploy`. For sov these are `deploy/**` and `packages/sov-ops/**`.

Gateway also requires approval for files under top-level `tests/`, `test_*.py` files anywhere, and files matched by `test.paths`.

## Limits of test execution

A pair result is trusted only as far as the checkout code it executes has been reviewed (other-family review, and Mark's merge on the trust root); code imported during the test session runs in the same process as the result plugin and is not sandboxed from it.

Hostile test code can lie to any CI that executes it. Each test run gets a fresh inherited descriptor for a nonce-named stream. The nonce is unpredictable before launch. Once launched, the child can discover and write to its own stream. The trusted parent checks the reported outcomes and exit status and writes the JUnit file outside the child's checkout, `HOME`, and `TMPDIR`. The descriptor separates result handling from the test subprocess. It provides no filesystem or process isolation from hostile code running under the same account.

During a package run, pair captures combined stdout and stderr from a pipe into an in-memory 64 KiB ring buffer so long or noisy runs (including successful ones) never write unbounded output to disk or retain more than 64 KiB in memory; successful runs discard the buffer on exit. On an unusable result stream or a package timeout, if the capture dropped any prefix (the ring buffer overflowed), pair suppresses the output tail completely and reports `output tail suppressed: capture truncated (<n> bytes seen)`; if any secret-named variable's value is longer than the retained capture window, pair suppresses the output tail and reports `output tail suppressed: secret longer than window` (keeping the same fail-closed status in both cases). Otherwise, pair strips ANSI escape sequences, decodes UTF-8 with replacement, scrubs environment variable values from the child and parent environments as `<env:NAME>` across the entire captured text before line splitting — scrubbing any non-empty value (length >= 1) for variables whose names match `TOKEN|SECRET|KEY|PASS|PASSWORD|BEARER|AUTH|DSN|CREDENTIAL|COOKIE|SESSION|PRIVATE|SIGNATURE` (case-insensitive), matching values shorter than 6 characters only as whole tokens (not adjacent to `[A-Za-z0-9_+/=.-]`), and scrubbing values of at least 6 characters as substrings for all variables — then drops environment-assignment lines (`NAME=...` and `export NAME=...`) and includes up to the last 40 lines capped at 8 KiB.

Pair also checks that the reported test count for each base test file holds steady or increases. A disappearance or decrease fails the check unless analyse approved the exact patch. Cross-family review in step 3 and runners that hold no secrets are the backstops for hostile test code.

The sandbox first-use caller pins the reviewed gateway-checks commit in both the reusable workflow ref and the `checks_sha` input. RM sets both pins in the sandbox PR after gateway-checks merges and updates the required-workflow ruleset pin separately. The keeper runs on aule-ops and polls the sandbox caller's `report / first-use` job.

## Invariant: sov-writer never gets the `workflows` permission

The first-use `checks_sha` pin lives in the sandbox caller workflow, a candidate-side file. That is safe only because the
`sov-writer` app (the agents' write path) has NO `workflows` permission, so agents cannot edit `.github/workflows`.
`sov-writer` must never be granted `workflows`; any change that needs it moves the pin into gateway-checks first.
(Helm-Aule trust-root review of step 2, 2026-11-24.)
