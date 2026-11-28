# Test-edit approvals

Store approvals as `<patch16>.json` in the target repository's configured `approvals.dir`. For `sovereignworks/sov`, use `approvals/sovereignworks__sov/<patch16>.json`. For `sovereignworks/gateway-sandbox`, use its legacy path `approvals/<patch16>.json`. The filename uses the first 16 hexadecimal characters of the stable patch ID. The required workflow reads the target's approval from the pinned gateway-checks commit and compares the full ID.

```json
{
  "patch_id": "0123456789abcdef0123456789abcdef01234567",
  "approved_by": "Helm",
  "at": "2026-11-24T13:31:31Z",
  "reason": "Reviewed the test change and its expected behavior."
}
```

Mark and Helm are authorized to write approvals through `sov-gateway-admin`. Helm writes them until story 75303bde ACTs. After that, the Helm approval-decider job writes them through `sov-gateway-admin`. That job is outside step 2.
