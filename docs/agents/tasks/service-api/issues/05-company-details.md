# 05 — Append and resolve Company details

Status: ready-for-human
Blocked by: 04

Preserve reported financial figures and select a reproducible snapshot for each assessment. See the [service API specification](../spec.md#company-details).

## Acceptance criteria

- [x] Implement snapshot creation and paginated history by Company and effective date range. Assign `source=internal`. Require a timezone-aware effective timestamp and positive integer employees.
- [x] Share EUR decimal-string validation across the service. Enforce precision without rounding. Preserve signed revenue, nullable or negative EBITDA and future-effective observations.
- [x] Resolve snapshots as of receipt with the highest internal ID breaking ties. For explicit UUIDs check Company ownership and eligibility. Distinguish missing history, unknown snapshot and future snapshot errors.

## Verification

Cover boundaries for money, timezone conversions, effective-time ties and explicit selection for the wrong Company. Verify that appending a correction preserves the earlier snapshot.

## Comments

Implemented Company details snapshot creation, paginated history, EUR decimal validation, and as-of-receipt/explicit snapshot resolution in [company_details.py](../../../../../src/api/company_details.py), [money.py](../../../../../src/api/money.py), and [business.py](../../../../../src/api/routers/business.py). Verified by [test_company_details_api.py](../../../../../tests/test_company_details_api.py) and [test_money.py](../../../../../tests/test_money.py).
