# Store and seed working capital risk data

Status: ready-for-human

Implement the [database and seed specification](../spec.md) and verify the
migrations and loader against PostgreSQL 18.

## Comments

Implemented the [schema](../../../../../src/db/models.py), one-time reference
migration and transactional company loader. The [integration tests](../../../../../tests/test_postgres.py)
cover table privileges, seed reruns, deployed model parity and scoring constraints.
