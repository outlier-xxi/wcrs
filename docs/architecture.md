# Working Capital Risk Scoring architecture

The lending system owns the application and makes the lending decision.
Working Capital Risk Scoring returns `low_risk` or `high_risk` and records which
financial snapshot and model deployment produced the result.

## System overview

```mermaid
flowchart TB
    Lender[Lending system] -->|Companies and scoring requests| API
    Operator[Model operator] -->|Register, test and deploy| API
    Traffic[Optional traffic generator] -.->|Synthetic requests| API

    subgraph Serving
        API[FastAPI service] -->|In-process prediction| Model[Risk model]
        API <-->|Business data, scoring history and model registry| DB[(PostgreSQL 18)]
    end

    subgraph Offline preparation
        Data[Reference dataset] --> Seeds[JSONL seeds]
        Data --> Profiles[Feature profiles and prediction baselines]
    end
    Seeds --> Migrate[Alembic migration job] -->|Schema and initial data| DB

    DB -->|Read-only queries| Monitor[Drift monitor]
    Profiles -->|Read-only files| Monitor
    API -->|Metrics| VM[VictoriaMetrics]
    Monitor -->|Metrics| VM
    API -->|JSON logs| FB[Fluent Bit]
    Monitor -->|JSON logs| FB
    FB --> VL[VictoriaLogs]
    VM --> Grafana[Grafana dashboards and alerts]
    VL --> Grafana
```

The [Compose stack](../compose.yaml) starts the migration job once PostgreSQL
is healthy. The API and monitor start independently after migrations succeed.
Live scoring requires PostgreSQL. It can continue if the monitor, metrics
collector or log pipeline becomes unavailable.

## Service boundaries

The [API](../src/api/app.py) runs one asynchronous Granian worker per container.
Replicas share PostgreSQL and keep their own connection pools and model caches.

| Interface | Responsibility |
| --- | --- |
| [Business](../src/api/routers/business.py) · `/api/v1/business` | Maintain company records and append financial snapshots. |
| [Scoring](../src/api/routers/scoring.py) · `/api/v1/scoring` | Submit assessments, retrieve results, test raw predictions and manage the model registry. |
| [Operations](../src/api/routers/operational.py) · `/health/live`, `/health/ready`, `/metrics` | Report worker liveness, database and active model readiness, and service metrics. |

The API trusts the caller-supplied `source_system` and has no built-in
authentication. An upstream gateway must authenticate callers and restrict
model administration, cross-source reads and telemetry access. See the
[access requirements](operations.md#security-source-boundary-and-private-access).

## Live scoring

```mermaid
sequenceDiagram
    participant L as Lending system
    participant A as Scoring API
    participant P as PostgreSQL
    participant M as In-process model
    L->>A: Submit application details and idempotency key
    A->>P: Look up key within source system
    alt New submission
        A->>P: Resolve company snapshot and commit submission
    else Existing submission
        A->>A: Check request hash and reuse stored submission
    end
    A->>P: Check prior live outcome
    alt Successful result already exists
        A-->>L: Return stored result
    else First attempt or retryable failure
        A->>P: Load pinned snapshot and current deployment
        A->>M: Predict with the selected model version
        M-->>A: Risk label or model error
        A->>P: Record attempt with deployment ID
        A-->>L: Return result or error
    end
```

- **Application identity.** The source system and external application ID
  identify an application. Reassessments use a new idempotency key and must
  refer to the same company. Reusing a key with a different payload returns
  `409 IDEMPOTENCY_CONFLICT`.
- **Snapshot selection.** The API uses the requested company snapshot or the
  latest one effective at receipt. Committing the submission before inference
  preserves that snapshot across crashes and retries.
- **Prediction.** The [heuristic](../src/scoring/heuristic.py) flags high risk
  when revenue per employee falls below its floor or the requested amount
  exceeds the configured share of revenue. Synchronous inference blocks the
  worker until it returns. The timeout discards late results.
- **Concurrency.** PostgreSQL allows at most one successful live result per
  submission. If concurrent attempts succeed, callers receive the stored
  winner. A retry after a transient failure can use a newer deployment.

See the [submission handler](../src/api/scoring_submissions.py),
[database diagrams](db.md) and [retry decision](adr/0002-retry-scoring-submissions.md).

## Model lifecycle

1. Register an immutable version with its implementation, code version,
   parameters, artifact hash and reference dataset version. Test it with a
   raw prediction, which creates no scoring submission.
2. Prepare the version's prediction baseline and roll out compatible code to
   every API replica before activation.
3. The [deployment handler](../src/api/deployments.py) verifies the candidate
   and runs a smoke test. A PostgreSQL advisory lock serializes the check of
   the expected active deployment and the insertion of the new deployment.
4. Each live attempt selects the latest deployment by deployment time, breaking
   ties by ID. A worker can reuse a [cached model](../src/scoring/cache.py)
   after this lookup. Rolling back appends a deployment of an earlier version,
   preserving the history of previous attempts.

If PostgreSQL or the active model is unavailable, API readiness returns
`503`. A background task retries verification. Operators need a route to
restore a valid deployment while replicas are out of normal traffic rotation.
See [rollout and recovery](operations.md#safe-rollout-across-replicas).

## Reference data and drift monitoring

The [offline dataset generator](../src/dataset/generate.py) produces a versioned
reference dataset from raw applications. Two workflows consume it.

- The [seed generator](../src/dataset/generate_seed_data.py) produces JSONL
  files bundled with [migrations](../migrations/versions/). These initialize
  regions, sectors, companies, financial snapshots and the initial model.
- Offline jobs build [feature profiles](../src/monitoring/profiles.py) per
  dataset and [prediction baselines](../src/monitoring/baselines.py) per model
  version and dataset. Compose mounts the resulting files read-only.

The [drift monitor](../src/monitoring/app.py) runs as a separate FastAPI service
with read-only database access. By default, every 15 minutes it groups
successful live results from the last 24 hours by deployment. Each observation
uses the exact snapshot scored. Once a deployment has 200 observations, the
monitor compares feature distributions using the population stability index
and Kolmogorov–Smirnov test, and measures the change in high-risk share.

VictoriaMetrics scrapes both services' `/metrics` endpoints. Fluent Bit forwards
structured logs to VictoriaLogs. Grafana queries both stores for dashboards
and alerts. Drift signals inform operators and do not trigger a model change.
See [observability](observability.md) for thresholds and queries.

## Deployment environments

- **Local.** [Docker Compose](build.md) binds services to localhost. The
  [traffic generator](../src/monitoring/traffic.py) is opt-in and sends real
  API requests that persist in PostgreSQL.
- **Development.** The [deployment override](../compose.deploy.yaml) enables
  continuous synthetic traffic and a Cloudflare tunnel, publishes the API
  and Grafana on all host interfaces, and evaluates a three-minute drift
  window every 15 seconds by default.
- **AWS target.** The [deployment mapping](operations.md#aws-deployment-mapping)
  describes separate Fargate services for the API and monitor, RDS for
  PostgreSQL, S3 for profiles and baselines, and managed observability services.
