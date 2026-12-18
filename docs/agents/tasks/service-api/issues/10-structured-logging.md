# 10 — Correlate HTTP and scoring events in JSON logs

Status: ready-for-agent
Blocked by: 09

Make incidents traceable across concurrent requests, retries and deployments. See the [service API specification](../spec.md#logging-and-metric-export).

## Acceptance criteria

- [ ] Emit JSON on stdout through the shared structlog logger. Bind request context for the duration of each request and clear it afterward. Include UTC time, service, environment and build.
- [ ] Log one completion per request except successful probes and scrapes. Emit the domain events and levels in the spec. Record identifiers, latency, source and outcome where applicable. Include `fast_review_required` on scoring failures.
- [ ] Keep Tax IDs, company names, amounts, request bodies, secrets and raw exceptions out of all application and server logs.

## Verification

Capture concurrent request logs with distinct IDs. Correlate retries, successes, failed rush reviews and deployments. Search output for injected sensitive test values and duplicate access events.

## Comments
