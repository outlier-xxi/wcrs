# 05 — Append and resolve Company details

Status: ready-for-agent
Blocked by: 04

Preserve reported financial figures and select a reproducible snapshot for each assessment. See the [service API specification](../spec.md#company-details).

## Acceptance criteria

- [ ] Implement snapshot creation and paginated history by Company and effective date range. Assign `source=internal`. Require a timezone-aware effective timestamp and positive integer employees.
- [ ] Share EUR decimal-string validation across the service. Enforce precision without rounding. Preserve signed revenue, nullable or negative EBITDA and future-effective observations.
- [ ] Resolve snapshots as of receipt with the highest internal ID breaking ties. For explicit UUIDs check Company ownership and eligibility. Distinguish missing history, unknown snapshot and future snapshot errors.

## Verification

Cover boundaries for money, timezone conversions, effective-time ties and explicit selection for the wrong Company. Verify that appending a correction preserves the earlier snapshot.

## Comments
