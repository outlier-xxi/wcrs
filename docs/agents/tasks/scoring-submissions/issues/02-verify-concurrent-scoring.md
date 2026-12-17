# 02: Verify concurrent retries and live scoring

**What to build:** Verify that when requests overlap, PostgreSQL still stores
only one submission per source and idempotency key and at most one successful
live result per submission.

**Blocked by:** 01 – [Migrate scoring history and allow reassessment](01-migrate-scoring-history.md)

**Status:** ready-for-human

- [x] Two independent transactions attempt to insert submissions with the same source and idempotency key and distinct public IDs. Exactly one commits and the other fails on uniqueness.
- [x] Two independent transactions attempt to record successful live results with distinct public IDs for that submission. Exactly one commits and the other fails on uniqueness.
- [x] After each race, a separate read confirms the single committed row and its expected references. The tests accept either winner.
- [x] Both cases exercise the application role against an isolated, migrated PostgreSQL 18 database. They coordinate overlapping transactions without relying on fixed sleeps and leave the shared seed database untouched.

## Comments

The [concurrency test](../../../../../tests/test_postgres_concurrency.py) verifies
overlapping retry and live-result inserts in an isolated PostgreSQL 18 database.
It observes the blocked transaction before committing and checks the winning
row and its references from a separate connection.
