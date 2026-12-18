# 04 — Register, find and update Companies

Status: ready-for-human
Blocked by: 01, 03

Allow integrations to discover a Company by Tax ID or public UUID and maintain its registry data. See the [service API specification](../spec.md#company-registration-and-lookup).

## Acceptance criteria

- [x] Implement registration, UUID lookup, body-based Tax ID lookup and PATCH. Apply identical Tax ID normalization on creation and lookup. Map duplicate registration to `COMPANY_ALREADY_EXISTS`.
- [x] Validate names, dates, INE and NACE codes. Keep Tax ID immutable. Permit only the four agreed mutable fields. Keep financial changes separate.
- [x] Provide complete Region and Sector lists with string codes and preserve leading zeroes. Return public identifiers and UTC timestamps.

## Verification

Test creation, seeded lookup, duplicate races, invalid and unknown codes, future dates, empty patches and immutable fields. Confirm Company updates preserve historical snapshots.

## Comments

Implemented Company registration, UUID and normalized Tax ID lookups, PATCH updates, and Region/Sector reference endpoints in [companies.py](../../../../../src/api/companies.py), [db.py](../../../../../src/api/db.py), and [business.py](../../../../../src/api/routers/business.py). Verified by [test_companies_api.py](../../../../../tests/test_companies_api.py).
