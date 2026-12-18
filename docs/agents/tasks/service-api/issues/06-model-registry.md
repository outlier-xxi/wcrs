# 06 — Register Models and immutable Model versions

Status: ready-for-human
Blocked by: 01, 03

Provide registry list, detail and append operations with server-owned implementation metadata. See the [service API specification](../spec.md#register-and-test-a-version).

## Acceptance criteria

- [x] Support unique Model names and the heuristic family. Map `heuristic_v1` to the packaged class, its parameter schema and implementation Git SHA. Reject unknown implementations and arbitrary import paths.
- [x] Validate the dataset version and parameters. Generate public UUIDs, timestamps, artifact metadata and the SHA-256 digest of compact key-sorted parameter JSON. Keep the validated string representation.
- [x] Load and verify the existing seed and new versions. Registration never changes the active deployment. Provide cursor pagination and filtering by Model.

## Verification

Round-trip the seeded parameters including `0.20`. Cover bad parameters, mismatched digest, incompatible implementation SHA, duplicate names, unknown resources and a service build newer than the implementation.

## Comments

Implemented Model and Model version registration, implementation registry/loader, and cursor pagination in [src/api/registry.py](../../../../../src/api/registry.py), [src/scoring/registry.py](../../../../../src/scoring/registry.py), [pagination.py](../../../../../src/api/pagination.py), and [scoring.py](../../../../../src/api/routers/scoring.py). Verified by [test_model_registry.py](../../../../../tests/test_model_registry.py), [test_pagination.py](../../../../../tests/test_pagination.py), and [test_scoring_registry_api.py](../../../../../tests/test_scoring_registry_api.py).
