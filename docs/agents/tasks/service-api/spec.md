# Service API v1

This specification defines the agreed v1 contract. See the
[glossary](../../../../GLOSSARY.md) for domain terms and the
[implementation tickets](#delivery-scope) for dependencies and tests.

## API boundaries

Deploy one async FastAPI service with one Granian worker per container.
Scale with additional containers. Give each API its own router and OpenAPI
documentation.

```mermaid
flowchart LR
    B[Business API] --> D[(Companies & snapshots)]
    S[Scoring API] --> L[Live scoring]
    L --> P[Prediction]
    L --> H[(Scoring history)]
    L --> D
    S --> R[Raw prediction]
    R --> P
    S --> M[(Model registry)]
    L --> M
    R --> M
    S -->|Read| H
    O[Operational API] --> T[Health and metrics]
```

Use plural kebab-case resource paths, snake_case JSON fields, ISO 8601
timestamps in UTC and decimal strings for money. Reject unknown request
fields. The service generates resource UUIDs and record timestamps.
Callers supply business dates and the submission idempotency key.

### Business API under `/api/v1/business`

| Resource | Operations |
| --- | --- |
| `companies`, `companies/{company_id}` | POST to register, GET or PATCH by UUID |
| `companies/lookup` | POST to retrieve by Tax ID |
| `companies/{company_id}/details` | POST to append, GET for financial history |
| `regions`, `sectors` | List reference values |

Companies and Company details are shared across sources and stand in for
upstream data ingestion for demo purposes.

### Scoring API under `/api/v1/scoring`

| Resource | Operations |
| --- | --- |
| `scoring-submissions` | POST for live scoring, GET to list or retrieve by UUID |
| `scoring-results` | GET recorded attempts (list or retrieve by UUID) |
| `predictions` | POST a Raw prediction for testing or troubleshooting |
| `models`, `model-versions`, `model-deployments` | POST to append, GET to list or retrieve by UUID |
| `model-deployments/active` | GET the active deployment |

The lending platform owns Applications and lending decisions. Return the
live prediction in the same HTTP request after persisting it. A high-risk
prediction is a success. A [Reassessment](../scoring-submissions/spec.md#submission-identity)
creates a separate Scoring submission with a fresh client UUIDv7 key.

Require `source_system` in the submission JSON body and as a query parameter
for submission reads. Accept `manual_entry`, `legacy_crm` and `new_partner_feed`.
Scope `scoring-submissions` reads, external Application IDs and idempotency keys
to the Source system (`scoring-results` accepts an optional `source_system`
filter). The service implements no authentication. Any caller can declare any
supported source, so source filtering alone provides no access control.

A Raw prediction uses annual revenue, employees, requested amount and
currency. Use the specified Model version or the Active model when the
version is omitted or null. Return the risk label, nullable score and
resolved Model version. No Company or Application is required. Write no
Scoring submission or Scoring result. Measure Raw predictions separately
and exclude them from live prediction distributions.

See [Model registration and deployment](#model-registration-and-deployment)
for the write contracts and activation checks.

### Operational API

Expose `/health/live`, `/health/ready` and an internal Prometheus-compatible
`/metrics` endpoint. Liveness checks the process. Readiness also requires
PostgreSQL connectivity and a usable Active model. Return 503 from readiness
if the database is unavailable, the deployment is missing or the model fails
to load or pass integrity checks. Keep a recovery path for administrators
when normal routing excludes unready instances.

Start VictoriaMetrics, VictoriaLogs, Fluent Bit and Grafana alongside the
API, PostgreSQL and migrations in the default Docker Compose stack. Provision
Grafana data sources and both dashboards automatically. Keep monitoring
failures independent of scoring availability. Make local retention configurable
with defaults of 30 days for metrics and 14 days for logs. Neither setting
expires scoring history in PostgreSQL.

| Component | Docker Compose | AWS deployment target |
| --- | --- | --- |
| Service | API container | Amazon ECS on Fargate |
| Database | PostgreSQL | Amazon RDS for PostgreSQL |
| Metrics | VictoriaMetrics scrapes `/metrics` | AWS Distro for OpenTelemetry scrapes `/metrics` and sends samples to Amazon Managed Service for Prometheus |
| Logs | Fluent Bit forwards JSON logs to VictoriaLogs | FireLens with Fluent Bit routes JSON logs to CloudWatch Logs |
| Dashboards | Grafana | Amazon Managed Grafana |

Use [structlog](../../../../src/common/log.py) for JSON logs on stdout.
Record the request ID, route, HTTP status, duration and applicable error code,
submission UUID and result UUID. Omit payloads, Tax IDs, company names,
financial figures and credentials. PostgreSQL retains the scoring history.

## Public identifiers and migration

Use UUIDv7 for Companies, Company details, Scoring submissions, Scoring
results, models, Model versions and Model deployments. The
[current schema](../../../../src/db/models.py) needs new public UUIDs for
Companies, Company details, models and Model deployments. Use INE community
codes for Regions and NACE codes for Sectors.

One Alembic revision, `0006`, backfills unique non-null UUIDv7s for those
four tables, supplies defaults for new rows and enforces unique model names.
Keep internal keys, references, existing public identifiers and history intact.
Extend the [application role grants](../../../../migrations/versions/0003_grant_application_privileges.py)
with INSERT on `models`, `model_versions` and `model_deployments`. Retain
SELECT and deny updates, deletes and truncation on the registry.

## Company and financial data

### Company registration and lookup

`POST /api/v1/business/companies` returns 201 with the complete Company,
including its public UUID, creation time and last modification time.

```json
{
  "tax_id": "B12345678",
  "name": "Example Company SL",
  "incorporation_date": "2015-03-12",
  "ine_community_code": "13",
  "nace_code": "K"
}
```

Normalize the Tax ID to uppercase and require nine alphanumeric characters.
Defer checksum validation. Return 409 for a duplicate normalized Tax ID.
Trim the required name and reject blank names. The optional incorporation
date cannot be in the future. Require an existing Region and Sector using
their codes as strings, preserving leading zeroes.

Retrieve by UUID with `GET /companies/{company_id}`. For Tax ID lookup,
send `{"tax_id":"B12345678"}` to `POST /companies/lookup`. Keeping the
Tax ID in the body avoids exposing it in URLs and access logs. Apply the
same normalization to registration and lookup.

`PATCH /companies/{company_id}` accepts name, incorporation date, INE code
and NACE code. The Tax ID is immutable. Reject empty patches and unknown
fields. Append a new snapshot for financial changes.

### Company details

`POST /api/v1/business/companies/{company_id}/details` returns 201 with
the new snapshot UUID. The service assigns `source=internal`. Reserve
`seed_data` for seed records and `application` for potential inline
financial data. Snapshot provenance is independent of `source_system`.

```json
{
  "effective_at": "2025-12-31T00:00:00Z",
  "employees": 25,
  "annual_revenue": "1500000.00",
  "annual_ebitda": "215000.00",
  "currency": "EUR"
}
```

Require a timezone-aware effective timestamp, a strictly positive integer
employee count, annual revenue and currency. Future snapshots are eligible
only once their effective time arrives. Preserve zero and negative revenue.
When the current heuristic receives such a snapshot, record a failed attempt
with `MODEL_INPUT_INVALID`. EBITDA can be absent, null or negative and
does not affect the current prediction. Never apply the historical dataset's
revenue scale corrections to incoming figures.

### Money

Accept only EUR for snapshots, live scoring and Raw predictions. Verify
the selected snapshot's currency before accepting a new submission.
Require finite decimal strings fitting `NUMERIC(18,2)` with at most 16
integer digits and two fractional digits. Reject JSON numbers, thousands
separators, scientific notation and excess precision. Normalize to two
decimal places before hashing, so `"1000"` and `"1000.00"` are equivalent.
The requested amount must be positive.

### Collection reads

Return `{"items":[],"next_cursor":null}` for an empty page. Use cursor
pagination with a default limit of 50 and a maximum of 200. Return complete
lists for Regions and Sectors.

| Collection | Filters |
| --- | --- |
| Company details | Company in path, effective date range |
| Scoring submissions | Source system, external Application ID, Company, date range |
| Scoring results | Submission, status, risk label, date range |
| Model versions | Model |
| Model deployments | Model version, date range |

Scoring submission reads always require the Source system, including individual
lookups and subsequent pages. Scoring result reads accept an optional
Source system filter.

## Live scoring

`POST /api/v1/scoring/scoring-submissions` requires a client UUIDv7 in the
`Idempotency-Key` header. Example body for a new submission

```json
{
  "source_system": "legacy_crm",
  "external_application_id": "APP-00042",
  "company_id": "019b34d0-76e2-7000-8000-000000000002",
  "requested_amount": "120000.00",
  "currency": "EUR",
  "fast_review_required": false,
  "referred_by_partner_channel": false
}
```

Trim `external_application_id`, preserve case and require 1–128 characters.
Accept only JSON booleans for both flags and default each to false.
Omitted and null `company_details_id` both request automatic selection.
Within a Source system, the same external Application ID must always refer
to the same Company. Enforce this even on simultaneous first submissions
using different keys. Reject a change with `APPLICATION_COMPANY_CONFLICT`.

Resolve the latest Company details for the Company with `effective_at` at
or before receipt. The highest internal ID breaks ties. An optional
`company_details_id` selects a specific eligible snapshot of that Company.
Keep that snapshot for the lifetime of the Scoring submission.

Within a Source system, compare the client UUIDv7 key and the SHA-256 hash
of the normalized, validated request including defaults. Resolve a retry
before looking up current financial data. A change to stored Company details
or to the Active model cannot invalidate a matching request.

| Request | HTTP | Outcome |
| --- | --- | --- |
| Fresh key, including a Reassessment | 201 on success | Create a submission and score it |
| Same key, changed request | 409 | `IDEMPOTENCY_CONFLICT` |
| Same request, concurrent attempts | See below | Both may compute, at most one live success commits |
| Same request, prior live success | 200 | Return the stored prediction without scoring again |
| Same request, prior transient failure | 200 on success | Append another attempt using the original submission |
| Same request, prior non-retryable failure | Original error status | Return the stored failure. Use a new key for a Reassessment. |

### Transactions and recovery

1. Validate the request and resolve submission identity. For a new submission,
   check for an active deployment, resolve the snapshot and commit the
   submission. A concurrent insert must respect the same source and key
   uniqueness rule and compare the stored request hash.
2. Recheck live results. If a new attempt is needed, select the Active model
   and keep that deployment for the attempt. Call the synchronous heuristic
   directly in the async request handler. Append the outcome and commit
   before responding.

Use optimistic concurrency. The heuristic is inexpensive and has no external
side effects. Allow concurrent computation and enforce one live success
through the [partial unique index](../../../../src/db/models.py). If another
attempt wins, read the committed success and return its identifiers, prediction
and Model version. A losing prediction must never reach the client.
If an attempt fails, persist its error and check for a committed live
success before replying. Return that success if visible, otherwise return
the failure. On every subsequent retry, a committed live success takes
precedence over any error, even one recorded later.

A crash between transactions can leave a submission without a result.
A matching retry can recover it. The [retry decision](../../../adr/0002-retry-scoring-submissions.md)
preserves the original snapshot even when the next attempt uses a new deployment.

Use configurable defaults of 1 second for database pool acquisition, 2 seconds
per database statement and 2 seconds for model execution. The overall
5-second HTTP deadline takes precedence over every individual budget. These
are initial settings pending load tests. Measure model execution with a
monotonic clock. If prediction returns after its budget, discard the prediction
and record `MODEL_TIMEOUT`. Direct synchronous execution blocks the event loop
until the heuristic returns. Neither deadline can interrupt a stuck call.

### Successful response

A successful response includes the public submission and result identifiers,
the upstream Application identity, the prediction, the Model version and
the time of scoring. For example, the current heuristic returns a null score.

```json
{
  "submission_id": "019b34d0-76e2-7000-8000-000000000003",
  "result_id": "019b34d0-76e2-7000-8000-000000000004",
  "external_application_id": "APP-00042",
  "source_system": "legacy_crm",
  "risk_label": "low_risk",
  "risk_score": null,
  "model_version": "019b34d0-76e2-7000-8000-000000000005",
  "scored_at": "2026-06-01T10:15:30.123Z"
}
```

## Model registration and deployment

All paths here are relative to `/api/v1/scoring`. Register a Model with
`POST /models` and a unique name. The only supported family is `heuristic`.
Return 201 with the Model UUID and creation time.

```json
{
  "name": "Working capital risk candidate",
  "family": "heuristic"
}
```

### Register and test a version

`POST /model-versions` accepts a Model UUID, supported implementation
identifier, dataset version and parameters. Registration leaves the Active
model unchanged.

```json
{
  "model_id": "019b34d0-76e2-7000-8000-000000000001",
  "implementation": "heuristic_v1",
  "training_dataset_version": "0.0.1",
  "params": {
    "revenue_per_employee_floor": "45000",
    "requested_to_revenue_ceiling": "0.15"
  }
}
```

Map `heuristic_v1` to the packaged [HeuristicRiskModel](../../../../src/scoring/heuristic.py),
its [HeuristicParams](../../../../src/scoring/contracts.py) and implementation
Git SHA. Store the fully qualified class name and that SHA as `code_version`.
The service build can change independently. Reject arbitrary imports and
unknown implementations. A threshold change requires only a new Model version
and deployment. A new algorithm requires a compatible service release first.

The service creates the version UUIDv7, timestamp, `artifact_format=json`,
null `artifact_uri` and SHA-256 digest of compact, key-sorted UTF-8 parameter
JSON. Validate the two positive decimal parameters and preserve their stored
string representation when checking the digest. Rewriting `"0.20"` as
`"0.2"` would invalidate the [seeded version](../../../../migrations/seed_data/model_versions.jsonl).

Use the returned version UUID to test a candidate with `POST /predictions`.

```json
{
  "annual_revenue": "1500000.00",
  "employees": 25,
  "requested_amount": "250000.00",
  "currency": "EUR",
  "model_version": "019b34d0-76e2-7000-8000-000000000005"
}
```

For these figures the requested amount exceeds the candidate's 15% ceiling.
Expect `high_risk`, a null score and the selected version UUID. The seeded
20% ceiling yields `low_risk` on the same inputs.

### Activate or roll back

Send the target version and the deployment observed by the caller to
`POST /model-deployments`. Require both fields. An explicit null expected
deployment is valid only when there is no deployment yet.

```json
{
  "model_version": "019b34d0-76e2-7000-8000-000000000005",
  "expected_active_deployment_id": "019b34d0-76e2-7000-8000-000000000006"
}
```

```mermaid
flowchart TD
    A[Resolve candidate and verify compatibility] --> B[Check artifact hash and parameters]
    B --> C[Initialize and run a smoke prediction]
    C --> D{Valid output?}
    D -->|No| E[Reject deployment]
    D -->|Yes| F[Acquire transaction advisory lock]
    F --> G{Expected active deployment matches?}
    G -->|No| H[409 ACTIVE_DEPLOYMENT_CHANGED]
    G -->|Yes| I[Append deployment and commit]
```

Any failed check leaves the Active model unchanged. Serialize only deployment
writes with the deployment lock. Re-read the active deployment under the lock
and assign deployment time there, preserving the
[ordering by deployment time and ID](../../../adr/0001-record-model-deployments.md).
Rollback appends a new deployment of an earlier version through this endpoint.

### Replica behavior

At startup, load and verify the Active model. On failure keep the process
live, report failed readiness, retry periodically and preserve access to
deployment operations for recovery. Before activating new code, ensure all
serving replicas can load it.

For every new live attempt, resolve the [active deployment](../../../../src/db/deployments.py)
from PostgreSQL. Pin it until the attempt finishes. Cache only verified
immutable Model versions per worker, keyed by version UUID, evicting the
least recently used entry above five versions. An activation takes effect
for the next lookup after commit. A rollback can reuse a cached version but
each new result references the new deployment. A cache hit cannot replace
the database lookup during an outage.

## Errors

All APIs use a common JSON response and a central catalogue of stable codes,
HTTP statuses, public messages and retryability. Clients branch on `error_code`.
Use `error_message` to explain the failure and `request_id` to find the
corresponding logs. Return an empty `details` array when there are no field
errors.

```json
{
  "error_code": "VALIDATION_ERROR",
  "error_message": "Request validation failed.",
  "request_id": "019b34d0-76e2-7000-8000-000000000001",
  "retryable": false,
  "details": [
    {
      "field": "requested_amount",
      "code": "MUST_BE_POSITIVE",
      "message": "Requested amount must be greater than zero."
    }
  ]
}
```

The following persistence rules apply to live scoring. A rejection creates
no scoring history. A failed attempt retains the submission and appends
a Scoring result with its Model deployment, error code and no prediction.

| HTTP | Error code | Retryable | Persistence | Public message |
| --- | --- | --- | --- | --- |
| 422 | `VALIDATION_ERROR` | No | Rejection | Request validation failed. |
| 404 | `COMPANY_NOT_FOUND` | No | Rejection | Company does not exist. |
| 409 | `COMPANY_DETAILS_MISSING` | No | Rejection | No financial snapshot is effective for this company. |
| 422 | `UNSUPPORTED_CURRENCY` | No | Rejection | Only EUR is supported. |
| 409 | `IDEMPOTENCY_CONFLICT` | No | Rejection | This idempotency key was already used with different request data. |
| 503 | `MODEL_UNAVAILABLE` | Yes | Rejection | No model is currently deployed. |
| 422 | `MODEL_INPUT_INVALID` | No | Failed attempt | The financial data does not meet the model's input requirements. |
| 500 | `MODEL_EXECUTION_FAILED` | No by default | Failed attempt | The model could not complete the assessment. |
| 503 | `MODEL_TIMEOUT` | Yes | Failed attempt | Scoring exceeded the execution time limit. |
| 500 | `MODEL_OUTPUT_INVALID` | No | Failed attempt | The model returned an invalid prediction. |
| 503 | `DATABASE_UNAVAILABLE` | Yes | Commit status may be unknown | The database is temporarily unavailable. |

Additional resource errors are non-retryable by default. Reject invalid
resource references before creating a submission.

| HTTP | Error code | Public message |
| --- | --- | --- |
| 409 | `COMPANY_ALREADY_EXISTS` | A company with this tax ID already exists. |
| 404 | `COMPANY_DETAILS_NOT_FOUND` | Financial snapshot does not exist for this company. |
| 422 | `COMPANY_DETAILS_NOT_EFFECTIVE` | Financial snapshot is not yet effective. |
| 422 | `INVALID_REGION` | Region code is unknown. |
| 422 | `INVALID_SECTOR` | Sector code is unknown. |
| 404 | `SUBMISSION_NOT_FOUND` | Scoring submission does not exist. |
| 404 | `RESULT_NOT_FOUND` | Scoring result does not exist. |
| 404 | `MODEL_NOT_FOUND` | Model does not exist. |
| 404 | `MODEL_VERSION_NOT_FOUND` | Model version does not exist. |
| 404 | `MODEL_DEPLOYMENT_NOT_FOUND` | Model deployment does not exist. |
| 422 | `UNSUPPORTED_MODEL_IMPLEMENTATION` | Model implementation is unsupported. |
| 422 | `INVALID_MODEL_PARAMETERS` | Model parameters are invalid. |
| 500 | `INTERNAL_ERROR` | An unexpected error occurred. |

For the following conflicts and model checks, only `MODEL_LOADING_FAILED`
is retryable by default. A deployment conflict requires the operator to
review the current deployment before resubmitting.

| HTTP | Error code | Public message |
| --- | --- | --- |
| 409 | `MODEL_ALREADY_EXISTS` | A model with this name already exists. |
| 409 | `ACTIVE_DEPLOYMENT_CHANGED` | The active deployment changed. Review it before deploying again. |
| 409 | `APPLICATION_COMPANY_CONFLICT` | This application already belongs to a different company. |
| 422 | `INCOMPATIBLE_MODEL_IMPLEMENTATION` | This service cannot run the selected model version. |
| 422 | `MODEL_INTEGRITY_CHECK_FAILED` | The stored model failed its integrity check. |
| 422 | `MODEL_SMOKE_TEST_FAILED` | The candidate failed its test prediction. |
| 503 | `MODEL_LOADING_FAILED` | The selected model could not be loaded. |

Use the same code in responses, stored failures, logs and metrics. Keep
sanitized diagnostics in PostgreSQL and sanitized exception context in logs.
Never return raw exceptions to callers.

## Logging and metric export

Generate a new UUIDv7 for every HTTP request, including retries. Return it
in `X-Request-ID`, include it in error bodies and bind it to request logs.
Retries share a submission ID and have distinct request IDs. Include UTC
time, level, event, service, environment and build version. On scoring
success include source system, submission and result IDs, Model version,
Model deployment ID, risk label and duration in milliseconds.
Include `fast_review_required` in `scoring_failed` events so operators
can identify failed rush reviews without an additional metric label.

Emit one `http_request_completed` event at INFO per request, excluding
successful health checks and metric scrapes. Emit domain events separately.

| Level | Events |
| --- | --- |
| INFO | `scoring_submission_created`, `scoring_succeeded`, `idempotency_replayed` |
| INFO | `model_version_registered`, `model_deployed` |
| WARNING | `idempotency_conflict` |
| ERROR | `scoring_failed`, `model_loading_failed` |

Use the Prometheus Python client. Keep route templates, methods, statuses,
Source systems, risk labels and error codes bounded. Exclude request IDs,
Company IDs and submission IDs from metric labels.

| Type | Metric | Labels |
| --- | --- | --- |
| Counter | `wcrs_http_requests_total` | `method`, `route`, `status_code` |
| Histogram | `wcrs_http_request_duration_seconds` | `method`, `route` |
| Gauge | `wcrs_http_requests_in_progress` | `method`, `route` |
| Counter | `wcrs_scoring_attempts_total` | `source_system`, `status` |
| Histogram | `wcrs_inference_queue_duration_seconds` | Only applicable when inference queues work |
| Histogram | `wcrs_scoring_duration_seconds` | `status` |
| Counter | `wcrs_predictions_total` | `source_system`, `risk_label` |
| Counter | `wcrs_scoring_errors_total` | `source_system`, `error_code` |
| Counter | `wcrs_idempotency_replays_total` | `source_system` |
| Counter | `wcrs_raw_predictions_total` | `status` |
| Gauge | `wcrs_active_model_info` | `model_version`, `deployment_id` |

Expose only the current deployment per instance on the model gauge. Use
PostgreSQL for historical attribution. Returning a stored prediction counts
as an HTTP request and an idempotency replay. It adds no attempt or prediction.

Measure HTTP duration end to end. Scoring duration covers model input
preparation, prediction and output validation. Direct execution has no
executor queue to measure. Export durations in seconds. The agreed initial
finite bucket boundaries below are in milliseconds.

| Histogram | Boundaries (ms) |
| --- | --- |
| HTTP | 1, 2.5, 5, 10, 25, 50, 75, 100, 150, 250, 500, 750, 1000, 1500, 2000, 3000, 5000 |
| Scoring | 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 15, 25, 50, 75, 100, 150, 250, 500, 750, 1000, 1500, 2000 |

### Grafana dashboard

The [WCRS Overview](../../../observability.md#dashboard) dashboard includes
these service API sections.

- **Service** shows request throughput, HTTP statuses, p50, p95
  and p99 latency, in-flight requests, errors and recent error logs. Queue
  latency applies only when there is a queue.
- **Scoring** shows the Active model and deployment, scoring
  throughput and latency, success and failure counts, risk labels, submission
  volume by Source system, error codes and idempotency replays.

### Initial alert conditions

| Severity | Condition |
| --- | --- |
| Critical | No ready instance for one minute |
| Critical | No usable active deployment |
| High | Failed scoring with `fast_review_required=true` |
| High | More than 1% failed attempts over five minutes, at least 100 attempts |
| Warning | HTTP p95 above 500 ms for five minutes |

Revisit thresholds after measuring production traffic. Defer feature drift
and prediction distribution change alerts to the drift monitoring spec.

## Delivery scope

Implement all three APIs, migrations, the error catalogue, tests and the
local observability stack. Document the AWS deployment and alert conditions.
Notification infrastructure and automated rollouts are outside this delivery.

| Implementation ticket | Blocked by |
| --- | --- |
| [01 Migrate public identifiers and registry privileges](issues/01-database-migration.md) | None |
| [02 Start async FastAPI with Granian](issues/02-service-runtime.md) | 01 |
| [03 Standardize request validation and HTTP errors](issues/03-error-contract.md) | 02 |
| [04 Register, find and update Companies](issues/04-companies.md) | 01, 03 |
| [05 Append and resolve Company details](issues/05-company-details.md) | 04 |
| [06 Register Models and immutable Model versions](issues/06-model-registry.md) | 01, 03 |
| [07 Activate, cache and roll back Model versions](issues/07-model-deployment.md) | 06 |
| [08 Score submissions and recover idempotent retries](issues/08-live-scoring.md) | 05, 07 |
| [09 Serve Raw predictions and scoring history](issues/09-predictions-and-history.md) | 08 |
| [10 Correlate HTTP and scoring events in JSON logs](issues/10-structured-logging.md) | 09 |
| [11 Expose Prometheus metrics and health probes](issues/11-metrics-and-health.md) | 09 |
| [12 Run local metric and log collection in Compose](issues/12-compose-monitoring.md) | 10, 11 |
| [13 Provision service and scoring dashboards](issues/13-grafana-dashboards.md) | 12 |
| [14 Verify the service and document operations](issues/14-end-to-end.md) | 13 |
