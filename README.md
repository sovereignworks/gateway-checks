# Gateway checks

The required workflow serves repositories configured at the pinned gateway-checks commit. Analyse and pair validate the full GitHub repository name and load its config before fetching the target. Analyse requires approval for test edits and for edits to configured protected paths. It checks the approval against the full stable patch ID. The rollback exception requires the `rollback` label, the `sov-writer[bot]` author, and a patch ID matching the inverse of exactly one first-parent main commit in the target repository.

## Onboard a repository

Add `repos/<owner>__<name>.toml` in a reviewed PR to this repository and include that commit in the required-workflow pin. Use the lowercase owner and repository name. This single file onboards the repository without a workflow edit.

- `test.command` is an argv array with exactly one `{junit}` placeholder for the Gateway result stream. Use `{checks}` to reference a test adapter in the pinned checks checkout.
- `protected.paths` lists repository-relative globs for paths that require approval. Gateway also requires approval for files under top-level `tests/`, `test_*.py` files anywhere, and files matched by `test.paths`. Use `*` within a path component and `**` to match zero or more components.
- `runner.label` records the repository's required runner label. The workflow currently dispatches jobs to `[self-hosted, gateway]`.
- `approvals.dir` is `approvals/<owner>__<name>` for newly onboarded repositories. See [Test-edit approvals](approvals/README.md).
- Set `test.paths` when the command expects an explicit selection. Pair matches these globs against the files tracked at each checked SHA and passes that revision's list as JSON in `GATEWAY_SELECTED_TESTS`. An empty selection fails the check.

The workflow loads its check scripts, test command, path rules, and approvals from the pinned checks checkout. It uses the target checkout for the code and tests under evaluation.

The Gateway runner needs Python 3.11 or newer. For `sovereignworks/sov`, it also needs pytest and the sov test dependencies already installed for `python3`. Each base and candidate invocation has up to 900 seconds. The check runs the selected files from `packages/*/tests` and performs no installs. Helm should confirm the initial sov protected paths in `repos/sovereignworks__sov.toml`.

## Limits of test execution

Hostile test code can lie to any CI that executes it. Each test run gets a fresh inherited descriptor for a nonce-named stream. The nonce is unpredictable before launch. Once launched, the child can discover and write to its own stream. The trusted parent checks the reported outcomes and exit status and writes the JUnit file outside the child's checkout, `HOME`, and `TMPDIR`. The descriptor separates result handling from the test subprocess. It provides no filesystem or process isolation from hostile code running under the same account.

Pair also checks that the reported test count for each base test file holds steady or increases. A disappearance or decrease fails the check unless analyse approved the exact patch. Cross-family review in step 3 and runners that hold no secrets are the backstops for hostile test code.

The sandbox first-use caller pins the reviewed gateway-checks commit in both the reusable workflow ref and the `checks_sha` input. RM sets both pins in the sandbox PR after gateway-checks merges and updates the required-workflow ruleset pin separately. The keeper runs on aule-ops and polls the sandbox caller's `report / first-use` job.

## Invariant: sov-writer never gets the `workflows` permission

The first-use `checks_sha` pin lives in the sandbox caller workflow, a candidate-side file. That is safe only because the
`sov-writer` app (the agents' write path) has NO `workflows` permission, so agents cannot edit `.github/workflows`.
`sov-writer` must never be granted `workflows`; any change that needs it moves the pin into gateway-checks first.
(Helm-Aule trust-root review of step 2, 2026-11-24.)
