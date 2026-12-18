# 01 — Migrate public identifiers and registry privileges

Status: ready-for-agent
Blocked by: None

Prepare PostgreSQL for public API lookups and append-only registry writes. See the [service API specification](../spec.md#public-identifiers-and-migration).

## Acceptance criteria

- [ ] Add revision `0006` after `0005` and align SQLAlchemy metadata, table and column comments. Backfill unique non-null UUIDv7s for Companies, Company details, Models and Model deployments. Provide UUIDv7 defaults for future inserts.
- [ ] Enforce unique Model names. If duplicate names prevent the migration, report the conflict and preserve existing records.
- [ ] Grant `wcrs_app` SELECT and INSERT on all three registry tables. Preserve other privileges, existing public identifiers, internal keys and relationships. Cover downgrade behavior.

## Verification

Run upgrade and downgrade tests with populated `0005` history and a fresh seed. Verify backfilled UUID versions, uniqueness, joins, new defaults, duplicate-name rejection, denied registry mutations and Alembic metadata parity.

## Comments
