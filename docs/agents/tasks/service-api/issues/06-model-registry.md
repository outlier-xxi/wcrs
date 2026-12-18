# 06 — Register Models and immutable Model versions

Status: ready-for-agent
Blocked by: 01, 03

Provide registry list, detail and append operations with server-owned implementation metadata. See the [service API specification](../spec.md#register-and-test-a-version).

## Acceptance criteria

- [ ] Support unique Model names and the heuristic family. Map `heuristic_v1` to the packaged class, its parameter schema and implementation Git SHA. Reject unknown implementations and arbitrary import paths.
- [ ] Validate the dataset version and parameters. Generate public UUIDs, timestamps, artifact metadata and the SHA-256 digest of compact key-sorted parameter JSON. Keep the validated string representation.
- [ ] Load and verify the existing seed and new versions. Registration never changes the active deployment. Provide cursor pagination and filtering by Model.

## Verification

Round-trip the seeded parameters including `0.20`. Cover bad parameters, mismatched digest, incompatible implementation SHA, duplicate names, unknown resources and a service build newer than the implementation.

## Comments
