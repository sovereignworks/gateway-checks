# gateway-checks (v0 skeleton, not yet required by any ruleset)
Protected repo (v0 skeleton) holding SOV's required checks. Coding agents (app sov-writer) have NO access to this repo.
The org ruleset on sovereignworks/sov requires workflow `.github/workflows/sov-required.yml` from THIS repo at a pinned sha
(ruleset rule type `workflows`), plus a merge queue with max_entries_to_merge = 1 (tested tree = landed tree).
Scripts under trusted/tools/ci/* are thin wrappers over today's gate code (sov_build, bt-ops pair_ok / land_check / bt_gate),
read from the BASE ref of the target repo, never from the candidate. Mapping to the 36 checks: notes/LAND-PATH-CHECKS-20261121.md.
Deploy, first use, rollback and self-verify (checks 31, 32, 27, 36) stay in the deploy job, not in PR checks.
