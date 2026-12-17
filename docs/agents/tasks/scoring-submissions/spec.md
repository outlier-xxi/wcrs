# PostgreSQL storage for scoring submissions

Status: ready-for-human

## Problem Statement

A lending platform may need a new assessment of the same Application after
the requested amount or Company details change. It may also retry a request
because a response was lost. The current uniqueness rule on the source system
and external Application ID prevents a second assessment. The database must
still prevent duplicate submissions when a client retries.

## Solution

The lending platform owns the Application. The scoring service records one
immutable **Scoring submission** for each assessment requested by the platform.
A **Scoring result** records one attempt to assess that submission.

Clients reuse the same idempotency key for retries and issue a fresh key for
each intentional reassessment, even when the inputs are identical. Each
submission can have at most one successful live result.

## User Stories

1. As a lending platform, I want to identify an Application by my own ID, so that I can trace every assessment back to the original request for working capital.
2. As a lending platform, I want to submit a revised amount under the same Application ID, so that I can reassess an offer without creating a new Application.
3. As a credit analyst, I want each submission to retain the Company details used at the time, so that I can explain a change in risk after new figures arrive.
4. As a credit analyst, I want to request another live assessment with unchanged inputs, so that I can obtain a fresh assessment after a Model deployment.
5. As a lending platform, I want one submission per idempotency key in my system, so that a retry cannot create a second submission.
6. As an operator, I want to retain the original request hash, so that I can distinguish repeated inputs from changes under the same key.
7. As an integration owner, I want keys scoped to my source system, so that another platform's requests cannot collide with mine.
8. As an operator, I want simultaneous retries to share a submission, so that two workers cannot record competing live successes.
9. As an operator, I want to retain failed attempts alongside a later success, so that I can reconstruct how a request recovered.
10. As a model owner, I want shadow and replay results to coexist with the live result, so that I can compare predictions without changing the live assessment.
11. As an auditor, I want each attempt linked to its Model deployment, so that I can distinguish two deployments of the same Model version.
12. As a database operator, I want the migration to preserve public identifiers and result history, so that existing references remain valid.

## Implementation Decisions

### Submission identity

- Rename the SQLAlchemy model `Application` to `ScoringSubmission` and the
  PostgreSQL table `applications` to `scoring_submissions`. Keep the internal
  primary key and the unique, server-generated public UUIDv7.
- Require `source_system` and `external_application_id`. Replace their joint
  uniqueness constraint with a non-unique index in that order. The pair
  identifies the upstream Application and can appear on many submissions.
- Retain the required client UUIDv7 `idempotency_key` and uniqueness on
  `(source_system, idempotency_key)`. This rule applies across all Applications
  from that source. Keep the 32-byte SHA-256 `request_hash` non-unique.
- Preserve the required Company details reference, receipt time, requested
  amount, currency, review and referral flags, defaults and validation rules.

The following cases each start with one stored submission for source A,
Application 42, key K1 and hash H1. All other fields are valid and each insert
uses a new public UUID.

| Source | External ID | Key | Hash | Expected database outcome |
| --- | --- | --- | --- | --- |
| A | 42 | K1 | H1 | Reject duplicate key |
| A | 42 | K1 | H2 | Reject duplicate key even when inputs change |
| A | 43 | K1 | H2 | Reject reuse of the key for another Application |
| A | 42 | K2 | H1 | Allow reassessment with identical inputs |
| A | 42 | K2 | H2 | Allow reassessment with changed inputs |
| B | 42 | K1 | H1 | Allow independent use by another source |
| A | null | K2 | H1 | Reject missing external ID |

### Scoring results

- Rename `scoring_results.application_id` to `scoring_submission_id` and
  preserve its required foreign key to the renamed table.
- Keep the partial unique index on the submission ID for successful live
  results. Two submissions for the same Application can each have a live
  success. Failed attempts, shadow results and replay results do not count
  toward that limit.
- Preserve the result validation rules. A success requires a risk label and
  permits a finite score. An error requires an error code and carries no
  prediction. Every attempt retains its Model deployment reference.

### Migration and compatibility

- Add a new Alembic revision after `0004`. Rename objects in place, align
  SQLAlchemy metadata and database comments, and preserve IDs, timestamps,
  hashes, financial snapshots, result links and append-only privileges.
- The previous schema permits null external IDs. If any exist, stop the
  upgrade atomically with a clear diagnostic so the operator can supply
  genuine upstream IDs. Never invent identifiers or discard history.
- On downgrade, restore the previous names, nullability and constraints.
  If a source has multiple submissions for one external ID, refuse the
  downgrade atomically because the old uniqueness rule cannot represent them.

## Testing Decisions

Use the existing PostgreSQL 18 integration suite as the single test boundary.
Exercise the migrated schema through reads and writes with the application
role. Assert accepted rows, rejected writes and preserved relationships.
Avoid assertions about generated constraint names or migration internals.

- Extend the existing scoring checks with the table above. Verify that
  missing keys, missing sources, invalid UUIDs, malformed hashes and invalid
  currency codes fail. Retain the amount and result validation checks.
- In an isolated database, race two transactions using the same source and
  key. Verify only one submission commits. Repeat for two live successes
  on that submission and verify only one commits.
- Store two submissions for one Application with different Company details.
  Verify both snapshots remain independently traceable. Record a failure
  then a live success for one submission, reject its second live success,
  and allow a live success for the other. Retain the shadow and replay checks.
- Extend the seed and privilege checks. A fresh upgrade starts with zero
  submissions and results. The application role can read and insert into
  both tables and cannot update, delete or truncate either.
- Use isolated migration databases and the migrator role for revision
  changes. Upgrade populated revision `0004`, verify the original identifiers
  and joins through Company details and Model deployment, then check a
  compatible downgrade. Exercise both incompatible data cases separately
  and verify that the prior schema and rows survive each refusal.
- Check that the upgraded schema matches the SQLAlchemy metadata with
  Alembic. Follow the existing rollback pattern for application-role tests.

## Out of Scope

- HTTP routes, payloads, response codes, request hashing rules, retry
  orchestration and decisions about when to run scoring again.
- Application origination, lending decisions, changes to Company details
  sources, model changes, and execution pipelines for shadow or replay modes.
- Renaming Application in the Reference dataset or changing historical
  migrations and seed data.

## Further Notes

This supersedes the [initial storage rules](../database-seeding/spec.md#write-rules)
for submission identity and follows the [updated table notes](../../../notes.md#tables).
The [Model deployment decision](../../../adr/0001-record-model-deployments.md)
continues to apply. The [glossary](../../../../GLOSSARY.md) defines Application.
Scoring submission and Scoring result are proposed additions for domain review.
