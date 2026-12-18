# Operations

Operational runbook for the Working Capital Risk Scoring service. See
[build](build.md) for local setup, [observability](observability.md) for
dashboards and queries, and the [service API spec](agents/tasks/service-api/spec.md)
for full endpoint contracts.

## Setup and runtime

Run one async FastAPI worker per container via Granian (`src.api.app:create_app`
with `--workers 1 --no-access-log`) and scale horizontally across containers.
Configure the process via environment variables or an ignored `.env` file
([settings.py](../src/common/settings.py)).

- **Migrations (`wcrs_migrator`)**: run `uv run alembic upgrade head` via the
  one-shot `migrate` service before starting or upgrading API replicas.
- **Runtime (`wcrs_app`)**: least-privilege role with `SELECT` on reference
  tables (`regions`, `sectors`), `SELECT`/`INSERT`/`UPDATE` on `companies`, and
  append-only `SELECT`/`INSERT` on `company_details`, `scoring_submissions`,
  `scoring_results`, `models`, `model_versions`, and `model_deployments`.
- **Drift monitor (`wcrs_monitor`)**: read-only role with `SELECT` on
  `models`, `model_versions`, `model_deployments`, `company_details`,
  `scoring_submissions`, and `scoring_results`. Runs in a separate long-lived
  container (`src.monitoring.app:create_monitor_app`) configured by
  `MONITOR_INTERVAL_SECONDS` (`900` s default), `MONITOR_WINDOW_HOURS` (`24` h
  default), `MONITOR_MIN_SAMPLES` (`200` observations default), and
  `MONITOR_PROFILES_DIR` (`./profiles` mounted read-only as `/profiles` in
  Compose). Build new immutable dataset profiles offline with
  `uv run python -m src.monitoring.profiles --dataset-dir <dir> --output-dir profiles`,
  and build immutable per-`(model_version, dataset_version)` prediction
  baselines under `profiles/baselines/` with
  `uv run python -m src.monitoring.baselines --dataset-dir <dir> --output-dir profiles --model-version-file <file>`.

## Validation rules

- **Strict JSON**: unknown fields are rejected (`422 VALIDATION_ERROR`).
- **Money and currency**: only `EUR` is accepted (`422 UNSUPPORTED_CURRENCY`).
  Monetary fields require finite `NUMERIC(18, 2)` decimal strings (rejecting JSON
  numbers, scientific notation, thousands separators, and >2 fractional digits);
  `requested_amount` must be positive.
- **Companies and snapshots**: `tax_id` is trimmed, uppercased, and checked for
  9 alphanumeric characters (checksum deferred). `incorporation_date` cannot be in
  the future, and `ine_community_code` / `nace_code` must exist. Snapshots require
  UTC-aware `effective_at` and positive integer `employees`; zero or negative
  `annual_revenue` is persisted (`source=internal`) and rejected at scoring time
  (`422 MODEL_INPUT_INVALID`).
- **Idempotency**: `POST /api/v1/business/scoring-submissions` requires a client
  UUIDv7 `Idempotency-Key` scoped per `(source_system, idempotency_key)` with a
  canonical SHA-256 request hash (`409 IDEMPOTENCY_CONFLICT` on mismatch).

## Timeout budgets

| Setting | Default | Scope |
| --- | --- | --- |
| `DB_POOL_TIMEOUT` | `1.0` s | AsyncPG pool connection acquisition |
| `DB_STATEMENT_TIMEOUT` | `2.0` s | Per PostgreSQL statement (`statement_timeout`) |
| `MODEL_TIMEOUT` | `2.0` s | Synchronous heuristic execution via monotonic clock |
| `HTTP_TIMEOUT` | `5.0` s | Overall request budget taking precedence over inner budgets |
| `MODEL_RECOVERY_INTERVAL` | `5.0` s | Background retry interval while unready |

Direct synchronous heuristic execution blocks the worker event loop until
`predict()` returns; `MODEL_TIMEOUT` discards late outputs (`503 MODEL_TIMEOUT`)
rather than interrupting a stuck call. Revisit initial defaults after load testing.

## Safe rollout across replicas

```mermaid
flowchart TD
    R["1. POST /model-versions (active unchanged)"] --> T["2. POST /predictions (Raw prediction test)"]
    T --> D{"New implementation or code_version?"}
    D -->|Yes| C["3a. Roll out compatible API containers"]
    D -->|No| A["3b. POST /model-deployments (with expected_active_deployment_id)"]
    C --> A
    A --> V["Verify hash, params, smoke test under advisory lock"]
    V -->|Valid & expected matches| L["4. Append deployment; replicas resolve on next request"]
    V -->|Conflict 409 or check fails 422| U["Active model unchanged"]
```

1. **Register and test**: `POST /api/v1/scoring/model-versions` appends an
   immutable version without changing the Active model. Test candidates with
   `POST /api/v1/scoring/predictions`.
2. **Code compatibility first**: if a new version uses a new `implementation` or
   `code_version`, roll out the compatible API container image to every serving
   replica before activating the version.
3. **Serialized activation**: `POST /api/v1/scoring/model-deployments` verifies
   compatibility, parameter schema, SHA-256 `artifact_hash`, and a smoke test
   before acquiring PostgreSQL `pg_advisory_xact_lock`, checking
   `expected_active_deployment_id` (`409 ACTIVE_DEPLOYMENT_CHANGED` on race),
   and appending the new deployment.
4. **Replica resolution and rollback**: every live attempt queries PostgreSQL
   ([deployments.py](../src/db/deployments.py)), pins the deployment until the
   attempt finishes, and caches up to 5 verified versions per worker in an LRU
   cache ([cache.py](../src/scoring/cache.py)). Cache hits never bypass
   PostgreSQL during a database outage. Roll back by posting an earlier
   `model_version` to `POST /api/v1/scoring/model-deployments`, which appends a
   new deployment without altering historical `scoring_results` or pinned snapshots.

## Recovery while unready

- `/health/live` returns `200` while the Granian worker is responsive.
- `/health/ready` checks PostgreSQL connectivity and a verified, smoke-tested
  Active model; it returns `503` (`{"status":"not_ready"}`) and clears
  `wcrs_active_model_info` if the database is unreachable, no deployment exists,
  or loading/verification fails.
- While unready, `run_model_recovery_loop` retries verification every
  `MODEL_RECOVERY_INTERVAL` (`5.0` s default).
- **Operator recovery path**: keep an internal administrative route to
  `/api/v1/scoring/model-deployments` (plus `/health/live` and `/metrics`) when
  load balancers remove unready instances from `/health/ready` rotation, so
  operators can activate or roll back to a valid model version to restore readiness.

## Alert thresholds

See [observability.md](observability.md#initial-alert-conditions) for PromQL and
VictoriaLogs expressions. Initial thresholds pending production calibration:

- **Critical**: no ready instance for `1m` (`/health/ready` fails or `up == 0`),
  or no usable active deployment (`absent(wcrs_active_model_info == 1)`).
- **High**: any failed scoring with `fast_review_required=true`
  (`service:wcrs-api _msg:scoring_failed fast_review_required:true`), >1%
  failed attempts over `5m` with at least `100` attempts, or provisioned drift
  monitor health alerts (`wcrs-monitor-eval-failed`,
  `wcrs-monitor-stale-or-missing`; see
  [monitor health alerts](observability.md#monitor-health-alerts)).
- **Warning**: HTTP p95 latency > `500 ms` over `5m`, or provisioned sustained
  drift alerts (`wcrs-drift-feature-sustained` and
  `wcrs-drift-prediction-sustained` with `for: 1m`; see
  [drift alerts](observability.md#drift-alerts)).

## AWS deployment mapping

```mermaid
flowchart LR
    ALB["Internal ALB / API Gateway"] --> ECS["Amazon ECS on Fargate (wcrs-api)"]
    ECS --> RDS["Amazon RDS for PostgreSQL 18"]
    MON["Amazon ECS on Fargate (wcrs-monitor)"] -->|"read-only"| RDS
    S3["Amazon S3 (reference profiles & baselines)"] --> MON
    ADOT["ADOT Collector"] -->|"/metrics"| ECS
    ADOT -->|"/metrics"| MON
    ADOT --> AMP["Amazon Managed Service for Prometheus"]
    ECS -->|"stdout JSON"| FL["FireLens + Fluent Bit"] --> CW["Amazon CloudWatch Logs"]
    MON -->|"stdout JSON"| FL
    AMP --> AMG["Amazon Managed Grafana"]
    CW --> AMG
```

| Component | Local Docker Compose | AWS deployment target |
| --- | --- | --- |
| Service | `api` container (Granian + FastAPI) | Amazon ECS on Fargate (`wcrs-api`) |
| Drift monitor | `monitor` container (Granian + FastAPI, read-only role) | Separate Amazon ECS on Fargate service (`wcrs-monitor`) |
| Reference profiles & baselines | `./profiles` mounted read-only (`/profiles`) | Amazon S3 versioned bucket/prefix (`profiles/` & `profiles/baselines/`) |
| Database | PostgreSQL 18 (`db`) | Amazon RDS for PostgreSQL |
| Metrics | VictoriaMetrics scrapes `/metrics` | ADOT scrapes `/metrics` and writes to Amazon Managed Service for Prometheus |
| Logs | Fluent Bit forwards JSON logs to VictoriaLogs | FireLens with Fluent Bit routes JSON stdout logs to CloudWatch Logs |
| Dashboards | Grafana | Amazon Managed Grafana |

## Security, source boundary, and private access

- **Caller-declared `source_system`**: the Business API accepts `manual_entry`,
  `legacy_crm`, and `new_partner_feed` in request payloads and query parameters.
  The service implements **no authentication**; any caller can declare any
  supported `source_system`. Source filtering scopes queries, external
  Application IDs, and idempotency keys, and provides **no access control**.
- **Private network access**: deploy all endpoints inside private VPC subnets
  behind internal load balancers or an API gateway that enforces authentication
  and authorization upstream. Restrict `/api/v1/scoring/*` and `/metrics` to
  internal operator and telemetry networks, while keeping an operator recovery
  path to `/api/v1/scoring/model-deployments` reachable when `/health/ready`
  returns `503`.
- **Log hygiene**: structured JSON logs omit request payloads, Tax IDs, company
  names, financial figures, credentials, and raw tracebacks.

## Local traffic simulation

Starting Docker Compose generates no synthetic Scoring submissions. Once the
local stack is healthy (`/health/ready`), operators can opt in to a bounded,
reproducible simulation with [traffic.py](../src/monitoring/traffic.py):

```bash
uv run python -m src.monitoring.traffic \
  --base-url "http://127.0.0.1:${API_PORT:-8000}" \
  --phase all \
  --rate 2 \
  --duration 30 \
  --seed 42 \
  --shift-factor 2.5 \
  --retry-rate 0.1
```

- **Phases and scaling**: `--phase all` runs `baseline`, `shifted`, and
  `recovery` in sequence across `--duration` using the same Company mix from
  `data/dataset/0.0.1/dataset.jsonl` (override with `--dataset-path` or run a
  single phase with `--phase baseline|shifted|recovery`). `baseline` and
  `recovery` preserve each Application's `source_system` and original
  `requested_amount`; `shifted` multiplies `requested_amount` by
  `--shift-factor`.
- **Reproducibility and idempotency**: repeating `--seed` reproduces the
  sampled sequence and retry pattern while generating a unique
  `external_application_id` and fresh UUIDv7 `Idempotency-Key` per new
  submission. Retries reuse the original payload and key (`200 OK` replay) and
  never create duplicate successes.
- **Stopping and summaries**: the run stops automatically after `--duration` or
  immediately on `Ctrl+C` (`SIGINT`) / `SIGTERM` after the in-flight request,
  emitting `traffic_phase_summary` JSON records (`successes`, `replays`,
  `errors`, `high_risk_count`, `high_risk_share`) without financial inputs.

### Localhost drift alert verification exercise

Use an isolated Compose stack with short monitor windows to verify collecting,
baseline, shifted firing, and recovery clearing behavior end-to-end without
affecting any shared environment:

1. **Start Compose with short monitor settings** (ensure `MONITOR_PASSWORD` is
   set and use a dedicated project name and non-conflicting ports when needed):

   ```bash
   COMPOSE_PROJECT_NAME=verify-drift COMPOSE_FILE=compose.yaml \
   MONITOR_INTERVAL_SECONDS=5 MONITOR_WINDOW_HOURS=0.025 MONITOR_MIN_SAMPLES=30 \
   docker compose up -d --build
   ```

2. **Check API and monitor availability** before generating any traffic:
   confirm `GET /health/ready` returns `200` on `api` and `monitor`, and
   `monitor` `/metrics` shows `wcrs_monitor_window_observations == 0`,
   `wcrs_monitor_window_state{state="empty"} == 1`, and no automatic traffic.
   Confirm `wcrs-drift-feature-sustained` and `wcrs-drift-prediction-sustained`
   are `Normal` in Grafana.
3. **Verify collecting-window guard** (`< 30` observations): run `15` baseline
   submissions (`--phase baseline --rate 3 --duration 5 --seed 42 --dataset-path data/dataset/0.0.1/dataset.jsonl`),
   wait `15s` (3 monitor cycles), and confirm `wcrs_monitor_window_ready == 0`,
   `wcrs_monitor_window_state{state="collecting"} == 1`, and neither drift alert
   triggers.
4. **Run baseline traffic** (`--phase baseline --rate 4 --duration 100 --seed 42`)
   across ready windows (`182`–`360` samples) and verify steady-state PSI
   remains `< 0.05` (`share=0.0`), high-risk share change is `0.00 pp`, and no
   false alarms fire.
5. **Run shifted traffic** (`--phase shifted --rate 4 --duration 140 --seed 42 --shift-factor 2.5`)
   until `wcrs-drift-feature-sustained` and `wcrs-drift-prediction-sustained`
   both enter `Alerting` (`~120s`, accounting for `for: 1m` plus VictoriaMetrics
   `30s` query latency offset). Open `wcrs-drift-overview` and use per-feature
   PSI and KS statistic/p-value panels to confirm only `requested_amount` and
   `requested_to_revenue` shifted (`p < 0.05`).
6. **Run recovery traffic** (`--phase recovery --rate 4 --duration 160 --seed 42`)
   until shifted observations leave the `90s` window and both alerts return to
   `Normal` (`~110`–`121s`), then tear down the isolated stack with
   `docker compose down -v`.

See [drift alerts](observability.md#drift-alerts) for recorded run metrics and
threshold review notes.

## Out of scope and deferred work

- **Automation and notifications**: automatic rollout/canary controllers and
  alert notification infrastructure (SNS, PagerDuty, Slack) are outside this
  delivery.
