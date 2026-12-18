# Observability and Alerts

Grafana provisions two read-only dashboards on startup via
[dashboards.yaml](../docker/grafana/provisioning/dashboards/dashboards.yaml)
against the `victoriametrics` and `victorialogs` datasources configured in
[datasources.yaml](../docker/grafana/provisioning/datasources/datasources.yaml).

```mermaid
flowchart LR
    API["Service API (src/api/metrics.py, src/common/log.py)"] -->|"/metrics scrape"| VM["VictoriaMetrics"]
    API -->|"fluentd JSON stdout"| FB["Fluent Bit"] --> VL["VictoriaLogs"]
    VM --> SO["Service Overview"]
    VL --> SO
    VM --> SC["Scoring Overview"]
    VL --> SC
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
  totals. Drift panels are omitted and deferred to the drift monitoring spec.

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
