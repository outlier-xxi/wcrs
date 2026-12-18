# 07 — Activate, cache and roll back Model versions

Status: ready-for-agent
Blocked by: 06

Activate a tested version across replicas and recover without rewriting deployment history. See the [service API specification](../spec.md#activate-or-roll-back).

## Acceptance criteria

- [ ] Add deployment history, detail and active reads. Check compatibility, integrity, parameters, initialization and smoke prediction before activation. Reject invalid candidates without changing the Active model.
- [ ] Serialize deployment writes with a transaction advisory lock, compare the expected deployment and assign deployment time under the lock. A null expectation is only valid for initial activation. Rollback appends a deployment.
- [ ] Resolve the active deployment from PostgreSQL for each new attempt. Cache at most five verified immutable versions per worker with LRU eviction. Retain the selected deployment for in-flight work.
- [ ] Verify on startup and retry periodically on failure. Keep the process live and recovery routes accessible while unready.

## Verification

Race two independent deployers against one expectation and verify one commit and one 409. Test initial deployment, failed checks, eviction, two replicas observing a switch, in-flight scoring, rollback, database outage and startup recovery.

## Comments
