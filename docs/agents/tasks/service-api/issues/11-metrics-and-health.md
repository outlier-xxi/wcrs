# 11 — Expose Prometheus metrics and health probes

Status: ready-for-human
Blocked by: 09

Expose bounded operational measurements and separate process health from scoring readiness. See the [service API specification](../spec.md#operational-api).

## Acceptance criteria

- [x] Implement `/health/live`, `/health/ready` and the internal `/metrics` endpoint. Check database connectivity and usable Active model for readiness. Allow registry recovery while unready.
- [x] Use the Prometheus Python client with the spec labels and bucket boundaries converted to seconds. Use route templates, export the current deployment per instance and retire stale gauge values.
- [x] Separate live scoring, Raw predictions and replay counts. Keep request and entity IDs out of labels. Direct prediction has no executor queue to instrument.

## Verification

Scrape after success, replay, error, raw prediction, deployment and rollback. Assert expected deltas, units, buckets, gauge cleanup and bounded labels. Verify liveness and readiness during dependency failures and recovery.

## Comments

Implemented Prometheus metrics with bounded labels and retired stale deployment gauges in [metrics.py](../../../../../src/api/metrics.py), alongside `/health/live`, `/health/ready`, and `/metrics` in [operational.py](../../../../../src/api/routers/operational.py), [deployments.py](../../../../../src/api/deployments.py), and [predictions.py](../../../../../src/api/predictions.py). Verified by [test_metrics_and_health.py](../../../../../tests/test_metrics_and_health.py).
