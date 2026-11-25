# Test-edit approvals

Store approvals at `approvals/<patch16>.json`, where `patch16` is the first 16 hexadecimal characters of the full stable patch ID. The required workflow reads the file from the pinned gateway-checks commit and compares the full ID.

```json
{
  "patch_id": "0123456789abcdef0123456789abcdef01234567",
  "approved_by": "Helm",
  "at": "2026-11-24T13:31:31Z",
  "reason": "Reviewed the test change and its expected behavior."
}
```

Mark and Helm are authorized to write approvals through `sov-gateway-admin`. Helm writes them until story 75303bde ACTs. After that, the Helm approval-decider job writes them through `sov-gateway-admin`. That job is outside step 2.
