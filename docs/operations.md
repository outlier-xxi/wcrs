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
- **Idempotency**: `POST /api/v1/scoring/scoring-submissions` requires a client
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

- **Caller-declared `source_system`**: `scoring-submissions` and
  `scoring-results` accept `manual_entry`, `legacy_crm`, and `new_partner_feed`
  in request payloads and query parameters. The service implements **no
  authentication**; any caller can declare any supported `source_system`. Source
  filtering scopes `scoring-submissions` queries, external Application IDs,
  optional `scoring-results` filters, and idempotency keys, and provides **no
  access control**.
- **Private network access**: deploy all endpoints inside private VPC subnets
  behind internal load balancers or an API gateway that enforces authentication
  and authorization upstream. Restrict model management and raw prediction
  routes (`/api/v1/scoring/models*`, `/api/v1/scoring/model-*`,
  `/api/v1/scoring/predictions`), cross-source `/api/v1/scoring/scoring-results`,
  and `/metrics` to internal operator and telemetry networks, while exposing
  `/api/v1/scoring/scoring-submissions` to authorized live scoring callers and
  keeping an operator recovery path to `/api/v1/scoring/model-deployments`
  reachable when `/health/ready` returns `503`.
- **Log hygiene**: structured JSON logs omit request payloads, Tax IDs, company
  names, financial figures, credentials, and raw tracebacks.

## Local traffic simulation

Default Compose startup generates no synthetic Scoring submissions. Run the
[Python CLI](../src/monitoring/traffic.py) manually once the local stack is ready.
It defaults to 5 new submissions per second for 900 seconds, with 1,500
submissions planned for each of the baseline, shifted, and recovery phases.
Override `--rate`, `--duration`, or `--phase` for a shorter check or a single phase.

The CLI samples `data/dataset/0.0.1/dataset.jsonl` by default. Supply
`--dataset-path` if the Reference dataset is elsewhere. Seed 42 repeats the
Company and Source system sequence and the retry pattern in each phase.
Each submission has a 10% probability of a planned retry. The shifted phase
multiplies requested amounts by 2.5 and rounds half up to cents. Baseline
and recovery use the original amounts. Each new
submission gets a unique external Application ID and UUIDv7 idempotency key.
Retries reuse the payload and key, so a replay creates no duplicate success.

The CLI stops automatically at the end of the run. Press Ctrl+C or send
SIGTERM to stop early and let the current submission finish. The
`traffic_phase_summary` records report planned and attempted submissions,
successes, replays, errors, and high-risk share without logging financial inputs.

### Recurring traffic

Use an isolated local stack with the [database credentials](build.md#postgresql-18)
and a readable Reference dataset. The optional `traffic` service waits for
API readiness and runs the same CLI with `--repeat`. At two new submissions
per second it plans 172,800 persisted submissions per day. Stopping the
generator leaves existing results in the database.

Start the demo with a three-minute monitor window and 15-second evaluations.
The standard 24-hour window blends many cycles together.

```bash
MONITOR_WINDOW_HOURS=0.05 MONITOR_INTERVAL_SECONDS=15 \
  docker compose --profile traffic up -d --build
docker compose logs -f traffic
```

By default each 900-second cycle splits evenly into baseline, shifted and
recovery phases. Set `TRAFFIC_PHASE=baseline` for steady traffic. Override
`TRAFFIC_RATE` (2 per second), `TRAFFIC_DURATION` (900 seconds per cycle),
`TRAFFIC_SHIFT_FACTOR` (2.5), `TRAFFIC_RETRY_RATE` (0.1) or
`TRAFFIC_DATASET_PATH` (host path to the JSONL file) as needed.
To change the running generator alone, then stop it and restore monitor defaults, run

```bash
TRAFFIC_RATE=5 TRAFFIC_PHASE=baseline docker compose up -d --no-deps traffic
docker compose stop traffic
docker compose up -d --no-deps monitor
```

### Continuous traffic on dev

[Dev deployment](../deploy/deploy-dev.sh) enables traffic automatically through
the [Compose override](../compose.deploy.yaml). It uses the four scoring inputs
from [139 reference applications](../deploy/traffic-0.0.1.jsonl) because deployment
excludes the local data directory. The monitor defaults to a three-minute window
and 15-second evaluations on dev. Synthetic submissions persist and contribute
to the same monitoring metrics as manual submissions.

All long-running dev services use `restart: always`. Docker restarts them when
the daemon returns, including manually stopped containers. The one-shot migration
job stays stopped. To pause traffic until Docker restarts or the next deployment,
run `docker compose stop traffic` in the deployment directory. Resume with
`docker compose start traffic`. To persist rate
or phase changes across deployments, set the variables above in the deployment
`.env` and run `docker compose up -d --no-deps traffic`.

### Localhost drift alert verification exercise

Use an isolated Compose stack because the API persists Scoring submissions.
Follow the [local setup](build.md) to configure credentials and prepare the
Reference dataset.

1. Start Compose with a 3-minute window, 15-second evaluations, and a 200-observation
   minimum per Model deployment. Use non-conflicting ports if another stack is running.

   ```bash
   MONITOR_WINDOW_HOURS=0.05 MONITOR_INTERVAL_SECONDS=15 MONITOR_MIN_SAMPLES=200 \
     docker compose -p verify-drift up -d --build
   ```

2. Check both readiness endpoints before generating traffic. Export any
   custom `API_PORT` and `MONITOR_PORT` values before running these commands.
   In monitor `/metrics`, confirm the active deployment's observation count
   is zero and `wcrs_monitor_window_state{state="empty"}` is `1`. Check that
   `wcrs-drift-feature-sustained` and `wcrs-drift-prediction-sustained` are
   `Normal` in Grafana.

   ```bash
   curl -fsS "http://127.0.0.1:${API_PORT:-8000}/health/ready" &&
     curl -fsS "http://127.0.0.1:${MONITOR_PORT:-8001}/health/ready"
   ```

3. Use a smoke test to check the collecting state. It plans 60 baseline
   submissions, below the 200-observation minimum. After an evaluation,
   confirm `wcrs_monitor_window_ready` is `0`,
   `wcrs_monitor_window_state{state="collecting"}` is `1`, and both alerts
   stay `Normal`. Wait for the window to return to `empty` before the full run.

   ```bash
   uv run python -m src.monitoring.traffic --base-url "http://127.0.0.1:${API_PORT:-8000}" \
     --phase baseline --rate 2 --duration 30
   ```

4. Start the full demo manually and keep the same Model deployment for all
   three 5-minute phases.

   ```bash
   uv run python -m src.monitoring.traffic --base-url "http://127.0.0.1:${API_PORT:-8000}"
   ```

   Compare phase summaries with Grafana throughput, latency, HTTP errors,
   idempotency replays, and live predictions. Track the active deployment's
   observation count, requested-amount PSI and KS, and change in high-risk share.
   Check for low steady-state PSI in baseline, a rise during the shift, and
   a return toward baseline as shifted observations leave the window.
   Compare only fresh, successful, ready windows. Record firing and recovery
   times in [drift issue 07](agents/tasks/drift-monitoring/issues/07-verify-drift-alerts.md).
   See the [expected observations](agents/tasks/traffic-generation/spec.md#experiment)
   and [alert thresholds and prior results](observability.md#drift-alerts).

5. To restore the standard 24-hour window and 15-minute evaluations, recreate
   the monitor without the temporary overrides.

   ```bash
   docker compose -p verify-drift up -d monitor
   ```

## Out of scope and deferred work

- **Automation and notifications**: automatic rollout/canary controllers and
  alert notification infrastructure (SNS, PagerDuty, Slack) are outside this
  delivery.
