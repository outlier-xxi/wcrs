# 14 — Verify the service and document operations

Status: ready-for-human
Blocked by: 13

Verify the complete workflow from a fresh stack and publish the operating instructions. See the [service API specification](../spec.md#delivery-scope).

## Acceptance criteria

- [x] Exercise registration, snapshot creation, submission, replay, reassessment, candidate testing, activation and rollback through HTTP. Verify history, metrics, request correlation and dashboards.
- [x] Document setup, validation, timeouts, safe rollout across replicas, recovery while unready, alert thresholds and the AWS deployment mapping. Explain the caller-declared source boundary and private access requirements.
- [x] Update the project build guide and concise design overview with relative links. Keep drift analysis in a future specification and automatic rollout and notification infrastructure outside this delivery.

## Verification

Run Ruff, the full suite, the PostgreSQL 18 integration suite against a fresh seeded test stack and Alembic metadata checks per the build guide. Confirm clean Compose startup and repeatable recovery without changing historical predictions.

## Comments

Added end-to-end HTTP lifecycle, observability, and documentation verification in [test_end_to_end.py](../../../../../tests/test_end_to_end.py), and published [operations.md](../../../../operations.md) alongside updates to [build.md](../../../../build.md), [observability.md](../../../../observability.md), and [DESIGN.md](../../../../../DESIGN.md).
