# 10 — Correlate HTTP and scoring events in JSON logs

Status: ready-for-human
Blocked by: 09

Make incidents traceable across concurrent requests, retries and deployments. See the [service API specification](../spec.md#logging-and-metric-export).

## Acceptance criteria

- [x] Emit JSON on stdout through the shared structlog logger. Bind request context for the duration of each request and clear it afterward. Include UTC time, service, environment and build.
- [x] Log one completion per request except successful probes and scrapes. Emit the domain events and levels in the spec. Record identifiers, latency, source and outcome where applicable. Include `fast_review_required` on scoring failures.
- [x] Keep Tax IDs, company names, amounts, request bodies, secrets and raw exceptions out of all application and server logs.

## Verification

Capture concurrent request logs with distinct IDs. Correlate retries, successes, failed rush reviews and deployments. Search output for injected sensitive test values and duplicate access events.

## Comments

Implemented structured JSON logging, request context binding/clearing, domain events, and sensitive-data redaction in [log.py](../../../../../src/common/log.py), [app.py](../../../../../src/api/app.py), [errors.py](../../../../../src/api/errors.py), and [scoring_submissions.py](../../../../../src/api/scoring_submissions.py). Verified by [test_structured_logging.py](../../../../../tests/test_structured_logging.py).
