# 11 — Expose Prometheus metrics and health probes

Status: ready-for-agent
Blocked by: 09

Expose bounded operational measurements and separate process health from scoring readiness. See the [service API specification](../spec.md#operational-api).

## Acceptance criteria

- [ ] Implement `/health/live`, `/health/ready` and the internal `/metrics` endpoint. Check database connectivity and usable Active model for readiness. Allow registry recovery while unready.
- [ ] Use the Prometheus Python client with the spec labels and bucket boundaries converted to seconds. Use route templates, export the current deployment per instance and retire stale gauge values.
- [ ] Separate live scoring, Raw predictions and replay counts. Keep request and entity IDs out of labels. Direct prediction has no executor queue to instrument.

## Verification

Scrape after success, replay, error, raw prediction, deployment and rollback. Assert expected deltas, units, buckets, gauge cleanup and bounded labels. Verify liveness and readiness during dependency failures and recovery.

## Comments
