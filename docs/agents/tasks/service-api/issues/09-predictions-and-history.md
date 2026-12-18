# 09 — Serve Raw predictions and scoring history

Status: ready-for-agent
Blocked by: 08

Let engineers test candidate versions and investigate stored assessments independently of live submission creation. See the [service API specification](../spec.md#collection-reads).

## Acceptance criteria

- [ ] Expose Raw predictions with explicit or active version selection using the same EUR and model contracts. Return the resolved version, label and nullable score without creating scoring history.
- [ ] Provide Business API submission and result list and detail reads scoped to the required Source system. Provide Scoring API access to recorded attempts for troubleshooting.
- [ ] Apply the agreed filters, cursor limits and terminal page response. Keep source filters on subsequent pages and hide internal IDs and diagnostic exceptions.

## Verification

Compare candidate and seeded predictions using the spec example. Verify unchanged table counts after raw success and failure. Test cross-source reads, multiple pages, tied timestamps, error results and unknown UUIDs.

## Comments
