# Observability and Alerts

Grafana provisions read-only dashboards on startup via
[dashboards.yaml](../docker/grafana/provisioning/dashboards/dashboards.yaml)
against the `victoriametrics` and `victorialogs` datasources configured in
[datasources.yaml](../docker/grafana/provisioning/datasources/datasources.yaml).

```mermaid
flowchart LR
    API["Service API (src/api/metrics.py, src/common/log.py)"] -->|"/metrics scrape"| VM["VictoriaMetrics"]
    API -->|"fluentd JSON stdout"| FB["Fluent Bit"] --> VL["VictoriaLogs"]
    MON["Drift Monitor (src/monitoring/metrics.py)"] -->|"/metrics scrape"| VM
    MON -->|"fluentd JSON stdout"| FB
    VM --> SO["Service Overview"]
    VL --> SO
    VM --> SC["Scoring Overview"]
    VL --> SC
    VM --> DR["Drift Overview"]
    VL --> DR
```

## Dashboards

- **Service overview** ([service-overview.json](../docker/grafana/dashboards/service-overview.json)):
  request throughput, HTTP status rates, p50/p95/p99 latency, in-flight requests,
  5xx/4xx error counts, and recent `level:error` logs. Queue latency
  (`wcrs_inference_queue_duration_seconds`) is omitted because synchronous
  execution has no inference queue.
- **Scoring overview** ([scoring-overview.json](../docker/grafana/dashboards/scoring-overview.json)):
  active model version and deployment (`wcrs_active_model_info`), scoring
  throughput and p50/p95/p99 latency, success/failure outcomes, live risk
  labels (`wcrs_predictions_total`), new submission volume by `source_system`
  from VictoriaLogs `scoring_submission_created` events, error codes, and
  idempotency replays. Raw predictions (`wcrs_raw_predictions_total`) and
  replays (`wcrs_idempotency_replays_total`) are excluded from live prediction
  totals. Drift panels live in a separate dashboard.
- **Drift overview** ([drift-overview.json](../docker/grafana/dashboards/drift-overview.json)):
  monitor evaluation status (`wcrs_monitor_evaluation_status`), last successful
  evaluation age (`wcrs_monitor_last_success_timestamp_seconds`), configured
  sample minimum (`wcrs_monitor_min_samples`), active deployment indicator
  (`wcrs_monitor_deployment_active`), per-deployment observation counts
  (`wcrs_monitor_window_observations`), readiness (`wcrs_monitor_window_ready`),
  window state (`empty`, `collecting`, `ready` via `wcrs_monitor_window_state`),
  and ready-window `requested_amount` drift (`wcrs_monitor_feature_psi`,
  `wcrs_monitor_feature_ks_statistic`, `wcrs_monitor_feature_ks_pvalue`), plus
  model prediction high-risk share (`wcrs_monitor_prediction_high_risk_live_share`),
  offline model baseline (`wcrs_monitor_prediction_high_risk_baseline_share`),
  signed percentage-point change (`wcrs_monitor_prediction_high_risk_share_change_pp`),
  and baseline availability (`wcrs_monitor_prediction_baseline_available`,
  distinguishing unavailable baselines from a measured zero). Prediction metrics
  reflect model predictions only, independent of repayment outcomes.

## Initial alert conditions

See [operations](operations.md) for runtime timeouts, recovery procedures, and
the AWS deployment mapping, and the
[service API specification](agents/tasks/service-api/spec.md#initial-alert-conditions).
Revisit thresholds after measuring production traffic.

| Severity | Condition | Query or filter |
| --- | --- | --- |
| Critical | No ready instance for one minute | `/health/ready` fails or `absent(up{job="wcrs-api"} == 1)` for `1m` |
| Critical | No usable active deployment | `absent(wcrs_active_model_info == 1)` (paired with `_msg:model_loading_failed`) |
| High | Failed scoring with `fast_review_required=true` | VictoriaLogs: `service:wcrs-api _msg:scoring_failed fast_review_required:true` |
| High | Over 1% failed attempts over 5m (`>= 100` attempts) | `(sum(increase(wcrs_scoring_attempts_total{status="error"}[5m])) / sum(increase(wcrs_scoring_attempts_total[5m]))) > 0.01 and sum(increase(wcrs_scoring_attempts_total[5m])) >= 100` |
| Warning | HTTP p95 above 500 ms for 5m | `histogram_quantile(0.95, sum by (le) (rate(wcrs_http_request_duration_seconds_bucket[5m]))) > 0.5` |

### Failed rush review log filter

Scoring failures emit `scoring_failed` with `fast_review_required` (see
[scoring_submissions.py](../src/api/scoring_submissions.py)) instead of adding a
metric label. Because [fluent-bit.conf](../docker/fluent-bit/fluent-bit.conf)
maps `event` to `_msg` (`_msg_field=event,log`), filter VictoriaLogs for
rush-review failures with:

```text
service:wcrs-api _msg:scoring_failed fast_review_required:true
```
