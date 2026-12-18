# 08 — Score submissions and recover idempotent retries

Status: ready-for-human
Blocked by: 05, 07

Support live scoring with a stable financial snapshot and at most one committed live success per submission. See the [service API specification](../spec.md#live-scoring).

## Acceptance criteria

- [x] Validate source, key, fields and defaults. Hash the normalized request and prioritize existing key checks over current snapshot resolution. Enforce one Company per upstream Application even when first submissions race with distinct keys.
- [x] Commit an eligible submission before scoring. Recheck history, select the deployment and run the heuristic directly. Measure elapsed time with a monotonic clock and discard late predictions. Persist each failed attempt with a safe diagnostic.
- [x] Allow optimistic concurrent computation. On competing successes return the committed winner. After a failure prefer a visible committed success. Replay permanent failures and retry transient failures against the original snapshot.
- [x] Return the agreed 201 or 200 response with public identifiers, prediction and timestamp. Never deliver an uncommitted prediction.

## Verification

Exercise independent connections for same-key races, changed payloads, conflicting Companies and mixed success and failure. Cover a crash between commits, a lost response, a deployment change before retry, normalized money, invalid model input and timeout.

## Comments

Implemented live scoring submissions, SHA-256 request hashing, snapshot pinning, monotonic budget checks, and optimistic concurrency / idempotent replay recovery in [scoring_submissions.py](../../../../../src/api/scoring_submissions.py) and [business.py](../../../../../src/api/routers/business.py). Verified by [test_scoring_submissions_api.py](../../../../../tests/test_scoring_submissions_api.py).
