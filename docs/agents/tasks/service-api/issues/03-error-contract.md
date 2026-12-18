# 03 — Standardize request validation and HTTP errors

Status: ready-for-human
Blocked by: 02

Give callers a stable error contract and a request ID for support. See the [service API specification](../spec.md#errors).

## Acceptance criteria

- [x] Define one catalogue covering every specified error code, HTTP status, retry flag and safe message. Use the same codes across persistence, logs and metrics.
- [x] Generate a fresh UUIDv7 per request and return `X-Request-ID` on success and failure. Include the same ID in the error body, even on a replay.
- [x] Translate request validation into field, code and message entries. Reject unknown fields and return an empty details list for non-field errors. Hide rejected values, raw exceptions and database diagnostics.

## Verification

Test catalogue coverage, invalid JSON and fields, unexpected exceptions, response headers, retryability and correlation. Assert sensitive input and stack traces never appear in error responses.

## Comments

Implemented the canonical error catalogue, UUIDv7 `X-Request-ID` correlation middleware, and strict validation handlers in [errors.py](../../../../../src/api/errors.py), [schemas.py](../../../../../src/api/schemas.py), and [app.py](../../../../../src/api/app.py). Verified across all error codes, validation translation, and redaction guarantees in [test_error_contract.py](../../../../../tests/test_error_contract.py).
