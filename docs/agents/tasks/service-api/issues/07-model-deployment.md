# 07 — Activate, cache and roll back Model versions

Status: ready-for-human
Blocked by: 06

Activate a tested version across replicas and recover without rewriting deployment history. See the [service API specification](../spec.md#activate-or-roll-back).

## Acceptance criteria

- [x] Add deployment history, detail and active reads. Check compatibility, integrity, parameters, initialization and smoke prediction before activation. Reject invalid candidates without changing the Active model.
- [x] Serialize deployment writes with a transaction advisory lock, compare the expected deployment and assign deployment time under the lock. A null expectation is only valid for initial activation. Rollback appends a deployment.
- [x] Resolve the active deployment from PostgreSQL for each new attempt. Cache at most five verified immutable versions per worker with LRU eviction. Retain the selected deployment for in-flight work.
- [x] Verify on startup and retry periodically on failure. Keep the process live and recovery routes accessible while unready.

## Verification

Race two independent deployers against one expectation and verify one commit and one 409. Test initial deployment, failed checks, eviction, two replicas observing a switch, in-flight scoring, rollback, database outage and startup recovery.

## Comments

Implemented serialized deployment activation/rollback, candidate pre-checks, 5-entry LRU model cache, and periodic startup/recovery loops in [src/api/deployments.py](../../../../../src/api/deployments.py), [src/db/deployments.py](../../../../../src/db/deployments.py), [cache.py](../../../../../src/scoring/cache.py), and [app.py](../../../../../src/api/app.py). Verified by [test_model_cache.py](../../../../../tests/test_model_cache.py) and [test_model_deployments_api.py](../../../../../tests/test_model_deployments_api.py).
