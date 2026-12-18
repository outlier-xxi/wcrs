# Design

Architecture and design summary for the Working Capital Risk Scoring service.
See [GLOSSARY.md](GLOSSARY.md) for domain terms,
[spec.md](docs/agents/tasks/service-api/spec.md) for the v1 API contract, and
[docs/adr/](docs/adr/0001-record-model-deployments.md) for architecture
decisions.

## Architecture

One async FastAPI service runs under a single Granian ASGI worker per container
and scales horizontally by adding containers. Business, Scoring, and Operational
APIs share one process and PostgreSQL 18 schema while exposing separate routers
and OpenAPI surfaces.

```mermaid
flowchart LR
    B["Business API (/api/v1/business)"] --> H[("Append-only snapshots, submissions & results")]
    S["Scoring API (/api/v1/scoring)"] --> L["Live scoring (2-tx optimistic concurrency)"]
    S --> R["Raw prediction"]
    S --> M[("Model registry & deployments")]
    L --> M
    L --> H
    S -->|Read| H
    L --> P["HeuristicRiskModel + ModelVersionCache"]
    R --> P
    O["Operational API (/health/live, /health/ready, /metrics)"] --> P
    O -->|"/metrics"| VM["VictoriaMetrics"]
    L & S & O -->|"stdout JSON (async fluentd)"| FB["Fluent Bit"] --> VL["VictoriaLogs"]
    VM & VL --> GF["Grafana"]
```

## Tradeoffs

- **Single worker + synchronous heuristic**: avoids Python multiprocessing
  overhead and an inference queue (`wcrs_inference_queue_duration_seconds` is
  omitted), while accepting that a slow synchronous `predict()` blocks the
  worker event loop until it returns (`MODEL_TIMEOUT` discards late results).
- **Two-transaction live scoring**: [ADR 0002](docs/adr/0002-retry-scoring-submissions.md)
  commits `scoring_submissions` with its pinned `company_details_id` before
  model execution, then enforces at most one live `success` per submission via
  PostgreSQL partial unique index `uq_live_success`. Retries return committed
  successes without re-scoring.
- **Append-only deployments and advisory lock**: [ADR 0001](docs/adr/0001-record-model-deployments.md)
  treats deployments and rollbacks as new `model_deployments` rows serialized by
  `pg_advisory_xact_lock` and `expected_active_deployment_id`. Every live attempt
  resolves the active deployment from PostgreSQL (`src/db/deployments.py`) and
  caches up to 5 verified immutable versions per worker.
- **Caller-declared `source_system`**: scopes Scoring API submission reads and
  idempotency keys without implementing authentication; upstream private
  networking and gateway auth are required (see [docs/operations.md](docs/operations.md)).
- **Decoupled observability**: non-blocking Docker `fluentd` logging and pull
  `/metrics` keep live scoring independent of monitoring outages.

## Deployment and operations

- Local build, Compose stack, migrations, and test execution: [docs/build.md](docs/build.md)
- Runtime timeouts, rollout, recovery, AWS mapping, and security boundaries: [docs/operations.md](docs/operations.md)
- Dashboards and initial alert queries: [docs/observability.md](docs/observability.md)

## Deferred and out of scope

- **Drift monitoring**: feature drift and prediction distribution change alerts
  are deferred to a future drift monitoring specification.
- **Rollout and notification infrastructure**: automated canary/rollout
  controllers and alert notification delivery (SNS, PagerDuty, Slack) are
  outside this delivery.
