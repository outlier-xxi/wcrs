# Working Capital Risk Scoring

See the [service architecture](docs/architecture.md) for the system overview and live scoring sequence.

- FastAPI returns a risk label for each assessment. Risk score is supported but not used right now.
- The lending system owns applications and lending decisions, out of the solution scope. We suggest that `external_application_id` is uniq in the lending system.
- Model registry and model deployment versioning are implemented in PG.
- Drift monitoring is implemented using a standalone read-only FastAPI service that periodically queries PostgreSQL, computes feature drift (NumPy PSI and SciPy KS test) and prediction drift (high-risk share shift against offline baselines), and exposes Prometheus metrics to VictoriaMetrics and Grafana.
- Reference dataset 0.0.1 was created from cleaned data.
- 2 notes categories were added to submission form.
- We use scoring_submissions instead of applications, for simplicity.
- Alembic migrations fill with seed data these tables: companies, company_details, regions, sectors
- Traffic generator is implemented to check drift monitoring.


- Results of [Data analysis](docs/data-analysis.md)
- [Contracts](docs/contracts.md)


## Live scoring

```mermaid
sequenceDiagram
    participant L as Lending system
    participant A as FastAPI
    participant P as PostgreSQL
    L->>A: HTTP scoring request
    A->>P: Commit submission with snapshot ID
    A->>P: Read active model deployment
    A->>A: Run heuristic
    A->>P: Save result with model deployment ID
    A-->>L: Return risk label
```

The API requires a positive EUR amount and rejects nonpositive revenue at
scoring time. Committing the submission before inference preserves the
financial snapshot across crashes. Each attempt uses the current deployment.
PostgreSQL permits one live success per submission, so retries with the same
source, key and payload return that success. Reassessment requires a new key.

Running the heuristic inline avoids a queue. A slow model blocks the worker,
so a heavier replacement would need isolated execution.

## Model changes

```mermaid
flowchart LR
    V[Register immutable version] --> T[Test raw predictions]
    T --> C{Hash, smoke test and expected deployment pass?}
    C -->|Yes| D[Append deployment]
    C -->|No| K[Keep current model]
```

For new thresholds, register updated parameters and rebuild the prediction baseline.
For a new formula, ship compatible code to every replica before activation.
Roll back by deploying the previous version again. Historical results retain
their original deployment IDs.

## Deployment and monitoring

Tracking errors, latency and readiness in Grafana. Every 15 minutes the monitor compares the last 24 hours of
live inputs and high-risk share against their respective
baselines. 

```mermaid
flowchart LR
    PG["PostgreSQL (read-only)"] -->|"Every 15m: 24h live window"| R{"Window ready? (>= 200 samples)"}
    PR["Reference profiles & baselines"] --> F
    PR --> P
    subgraph Monitor["Drift monitor (FastAPI)"]
        R -->|"No (readiness only)"| M["Prometheus /metrics"]
        R -->|Yes| F["Feature drift (PSI, KS)"]
        R -->|Yes| P["Prediction drift (high-risk share)"]
        F --> M
        P --> M
    end
    M -->|"Scrape"| VM["VictoriaMetrics"]
    VM --> GF["Grafana dashboards & alerts"]
```

- [operations runbook](docs/operations.md)
- [monitoring thresholds](docs/observability.md)

## TODO

What's left

- Check model deployments
- Design, outline canary and shadowing. `execution_mode` is already implemented in `submission_results`.
- Check alert notifications
- Check alerts for rush review flag in submission, when scoring failed.
- Design and simulate repayments to scoring results to measure defaults by risk label
- Lock dependency versions in pyproject.toml using exact number versions or just major numbers.
