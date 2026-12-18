# 04 — Register, find and update Companies

Status: ready-for-agent
Blocked by: 01, 03

Allow integrations to discover a Company by Tax ID or public UUID and maintain its registry data. See the [service API specification](../spec.md#company-registration-and-lookup).

## Acceptance criteria

- [ ] Implement registration, UUID lookup, body-based Tax ID lookup and PATCH. Apply identical Tax ID normalization on creation and lookup. Map duplicate registration to `COMPANY_ALREADY_EXISTS`.
- [ ] Validate names, dates, INE and NACE codes. Keep Tax ID immutable. Permit only the four agreed mutable fields. Keep financial changes separate.
- [ ] Provide complete Region and Sector lists with string codes and preserve leading zeroes. Return public identifiers and UTC timestamps.

## Verification

Test creation, seeded lookup, duplicate races, invalid and unknown codes, future dates, empty patches and immutable fields. Confirm Company updates preserve historical snapshots.

## Comments
