# Gateway checks

Step 2 required checks cover `sovereignworks/gateway-sandbox` and `sovereignworks/sov`. First use runs for the sandbox. Pair and first use select the test command by repository name from `repos/` at the trusted gateway-checks checkout. Analyse checks repository-specific test-edit approvals against the full stable patch ID. The rollback exception requires the `rollback` label, the `sov-writer[bot]` author, and a patch ID matching the inverse of exactly one first-parent main commit.

## Limits of test execution

Hostile test code can lie to any CI that executes it. Each test run gets a fresh inherited descriptor for a nonce-named stream. The nonce is unpredictable before launch. Once launched, the child can discover and write to its own stream. The trusted parent checks the reported outcomes and exit status and writes the JUnit file outside the child's checkout, `HOME`, and `TMPDIR`. The descriptor separates result handling from the test subprocess. It provides no filesystem or process isolation from hostile code running under the same account.

Pair also checks that the reported test count for each base test file holds steady or increases. A disappearance or decrease fails the check unless analyse approved a test edit for the exact patch. Cross-family review in step 3 and runners that hold no secrets are the backstops for hostile test code.

The first-use caller pins the reviewed gateway-checks commit in both the reusable workflow ref and the `checks_sha` input. RM sets both pins in the sandbox PR after gateway-checks merges and updates the required-workflow ruleset pin separately. The keeper runs on aule-ops and polls the sandbox caller's `report / first-use` job.

## Invariant: sov-writer never gets the `workflows` permission

The first-use `checks_sha` pin lives in the sandbox caller workflow, a candidate-side file. That is safe only because the
`sov-writer` app (the agents' write path) has NO `workflows` permission, so agents cannot edit `.github/workflows`.
`sov-writer` must never be granted `workflows`; any change that needs it moves the pin into gateway-checks first.
(Helm-Aule trust-root review of step 2, 2026-11-24.)
