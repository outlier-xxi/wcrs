# Drift monitoring

Run one long-lived Python service in a separate Docker Compose container.
Live scoring stays independent of the monitor. On AWS, run the monitor as
its own ECS Fargate service.

```mermaid
flowchart LR
    API[Scoring API] --> DB[(PostgreSQL)]
    DB -->|Read-only| Monitor[Drift monitor]
    Profiles[Versioned reference profiles] --> Monitor
    Monitor -->|/metrics| VM[VictoriaMetrics]
    VM --> Grafana[Grafana dashboards and alerts]
```

## Reference profiles

Build an immutable profile offline for each validated
[Reference dataset](../reference-dataset/spec.md) version. Record the dataset
checksum, feature definitions, fixed PSI bin boundaries and proportions,
and sorted values for KS. Compute the baseline high-risk share separately
for each Model version and dataset pair.

Resolve each Scoring result through its [Model deployment](../../../adr/0001-record-model-deployments.md)
to the Model version's `training_dataset_version`. Load and cache the matching
profile from a read-only mount locally or S3 on AWS. Publishing a dataset
alone never changes the baseline. A rollback restores the earlier Model
version's baseline in a new deployment.

## Evaluation

Every 15 minutes, use SQLAlchemy Core and a read-only PostgreSQL role to
query successful live `scoring_results` from the last 24 hours by result time.
Join `scoring_submissions` to the exact `company_details` snapshot it references.
Count each successful submission once, including intentional Reassessments.
Evaluate each deployment separately once it has 200 observations. Make the
interval, window and minimum sample size configurable.

Use the same transformations offline and in production for `annual_revenue`,
`employees`, `requested_amount`, `revenue_per_employee` and `requested_to_revenue`.

- Calculate PSI with NumPy using reference bins and consistent empty-bin smoothing.
  Start with 0.10 for warning and 0.25 for high drift. The share of drifted
  features is the fraction of the five features at or above the warning threshold.
- Report the two-sample KS statistic and p-value with SciPy for diagnosis.
- Track the percentage-point change in high-risk share against the model baseline.

## Metrics and alerts

Expose cached aggregates, sample count, window readiness, evaluation status
and last successful evaluation time at `/metrics`. Scrapes never trigger work.
Extend [Grafana monitoring](../../../observability.md) to alert on sustained
drift in ready windows and separately on failed or stale evaluations.

Calibrate thresholds against simulated baseline traffic. Increase requested
amounts to verify that drift alerts fire, then restore baseline traffic and
verify that alerts clear as the shifted observations leave the window.
