# 01: Migrate scoring history and allow reassessment

**What to build:** Allow a lending platform to request multiple assessments of
one Application while keeping every submission and result traceable. A new
idempotency key starts a separate assessment. Reusing the key within the same
source cannot create another submission.

**Blocked by:** None (can start immediately)

**Status:** ready-for-human

- [x] One new Alembic revision after 0004 renames applications to scoring_submissions and the result foreign key to scoring_submission_id in place. The ScoringSubmission model and database comments agree with the migrated schema. Alembic reports no differences.
- [x] On PostgreSQL 18, upgrading populated data preserves primary keys, public UUIDs, timestamps, request hashes and links to Company details, scoring results and Model deployments. A compatible downgrade restores the old names, nullability and constraints.
- [x] An upgrade with missing external IDs and a downgrade with repeated external IDs within a source each fail with a clear diagnostic. Each failure leaves the prior schema and data intact.
- [x] A fresh upgrade starts with empty submission and result tables. The application role can read and insert into both but cannot update, delete or truncate either.
- [x] A non-unique index supports lookup by source system and external Application ID. Both fields are required. A fresh key permits a new submission with identical or changed inputs. Two submissions can retain different Company details for the same Application.
- [x] A source cannot reuse a key, even with a different hash or Application. Another source can use the same key. PostgreSQL rejects missing keys, invalid UUIDv7 values, hashes of lengths other than 32 bytes, invalid amounts and invalid currency codes.
- [x] Each submission can have its own successful live result. A second live success fails. Errors, shadow results and replay results remain traceable alongside the live success. Existing prediction and error validation still applies.
- [x] Integration tests cover the submission identity cases in the [spec](../spec.md#submission-identity), the scoring outcomes and the privilege checks using the application role. Isolated migration tests exercise both successful and refused upgrades and downgrades with the migrator role.

## Comments

[Revision 0005](../../../../../migrations/versions/0005_record_scoring_submissions.py)
renames scoring history in place and aligns it with the
[SQLAlchemy models](../../../../../src/db/models.py). The
[application-role tests](../../../../../tests/test_postgres.py) cover identity,
scoring outcomes and append-only privileges. The
[migration tests](../../../../../tests/test_postgres_migrations.py) verify history
preservation and atomic refusal in both migration directions. Alembic reported
no schema differences on PostgreSQL 18.
