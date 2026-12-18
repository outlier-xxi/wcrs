# 03 — Standardize request validation and HTTP errors

Status: ready-for-agent
Blocked by: 02

Give callers a stable error contract and a request ID for support. See the [service API specification](../spec.md#errors).

## Acceptance criteria

- [ ] Define one catalogue covering every specified error code, HTTP status, retry flag and safe message. Use the same codes across persistence, logs and metrics.
- [ ] Generate a fresh UUIDv7 per request and return `X-Request-ID` on success and failure. Include the same ID in the error body, even on a replay.
- [ ] Translate request validation into field, code and message entries. Reject unknown fields and return an empty details list for non-field errors. Hide rejected values, raw exceptions and database diagnostics.

## Verification

Test catalogue coverage, invalid JSON and fields, unexpected exceptions, response headers, retryability and correlation. Assert sensitive input and stack traces never appear in error responses.

## Comments
