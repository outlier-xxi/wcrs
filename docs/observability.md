# Observability and Alerts

Grafana provisions a read-only dashboard via
[dashboards.yaml](../docker/grafana/provisioning/dashboards/dashboards.yaml)
against the `victoriametrics` and `victorialogs` datasources configured in
[datasources.yaml](../docker/grafana/provisioning/datasources/datasources.yaml).

```mermaid
flowchart LR
    API["Service API (src/api/metrics.py, src/common/log.py)"] -->|"/metrics scrape"| VM["VictoriaMetrics"]
    API -->|"fluentd JSON stdout"| FB["Fluent Bit"] --> VL["VictoriaLogs"]
    MON["Drift Monitor (src/monitoring/metrics.py)"] -->|"/metrics scrape"| VM
    MON -->|"fluentd JSON stdout"| FB
    VM --> GF["Grafana WCRS Overview"]
    VL --> GF
```

## Dashboard

Open **WCRS Overview** at the top level of **Dashboards** (links at the top jump
to **Alert rules** and **Explore**). Drift, Scoring, and
Service share a six-hour default range. The time picker changes the history
shown in all three sections. Drift and Service summaries show the state at
the end of that range. Scoring totals cover the entire selected range. The
[dashboard definition](../docker/grafana/dashboards/wcrs-overview.json)
keeps the existing drift UID (`wcrs-drift-overview`) so existing alert links
open their panels in **Drift**.

When updating an existing Grafana instance, rename the old **WCRS** folder to
**Alert rules** before reloading alert provisioning. This keeps the existing
folder UID for the provisioned Grafana-managed rules.

- **Drift** separates distribution changes from monitor health. **High PSI**
  means a feature reached the high threshold. **Widespread** means at least
  40% reached the warning threshold with none reaching high. **High + widespread**
  means both hold. **High-risk gap**
  shows the signed change from the model baseline, highlighted at ±10 percentage
  points. These are snapshot values. [Drift alerts](#drift-alerts) require a
  sustained change. A healthy monitor can report drift.
  The schedule shows the active deployment's lookback and evaluation interval.
  Use **Last success** (`wcrs_monitor_last_success_timestamp_seconds`) and
  the observed and required sample counts to check for stale or incomplete
  windows. The PSI chart ranks the latest values for `requested_amount`,
  `employees`, `annual_revenue`, `revenue_per_employee`, and
  `requested_to_revenue` against the Reference dataset, alongside the warning
  and high thresholds. **Feature drift breakdown** shows all five features
  side by side with PSI, KS statistic, and KS p-value for the latest ready
  snapshot. **Drifted feature share**
  (`wcrs_monitor_drifted_features_share`) shows the percentage of features
  reaching the PSI warning threshold over time, with a 40% reference line for
  the alert condition based on share. Both charts require a fresh, successful
  evaluation with a ready window.
  Prediction panels compare the live high-risk share
  (`wcrs_monitor_prediction_high_risk_live_share`) with the offline model
  baseline (`wcrs_monitor_prediction_high_risk_baseline_share`) and show the
  difference in percentage points
  (`wcrs_monitor_prediction_high_risk_share_change_pp`). The baseline status
  (`wcrs_monitor_prediction_baseline_available`) explains why a comparison may
  be unavailable. These predictions are independent of repayment outcomes.
  Expand **Drift diagnostics** for observation history, deployment identifiers,
  thresholds, historical KS statistics and p-values (with a `p = 0.05` guide),
  and monitor logs.
- **Scoring** summarizes live predictions (`wcrs_predictions_total`), high-risk
  share, scoring errors, and idempotent replays for the selected time range.
  Prediction totals exclude raw predictions and replays. The charts show
  attempts (`wcrs_scoring_attempts_total`), model scoring latency, high-risk
  share, and new Scoring submissions by source from VictoriaLogs
  `scoring_submission_created` events. Expand **Scoring diagnostics** for the
  active model and deployment (`wcrs_active_model_info`), error codes, and
  replays by source. An available API scrape with no recorded errors shows
  zero. If **High-risk share** shows **No scores**, widen the range to find
  scoring activity. **No API data** means there was no successful scrape.
- **Service** shows whether VictoriaMetrics could scrape the API. Check
  `/health/ready` separately for readiness. Traffic and in-flight panels exclude
  `/metrics` and `/health/*` so probes cannot make an idle API look busy.
  HTTP status rates, p50/p95/p99 latency (with a `500 ms` p95 warning guide),
  and 5xx/4xx errors include all routes and are labeled accordingly.
  Use the recent `level:error` logs to investigate failures.

## Initial alert conditions

Grafana provisions these rules on startup from
[service-scoring-alerts.yaml](../docker/grafana/provisioning/alerting/service-scoring-alerts.yaml)
(`folder: Alert rules`, evaluation interval `10s`). See [operations](operations.md)
for runtime timeouts, recovery procedures, and the AWS deployment mapping, and
the [service API specification](agents/tasks/service-api/spec.md#initial-alert-conditions).
Revisit thresholds after measuring production traffic and configure external
contact points before production use.

| Rule UID | Severity | Condition | `for` | Query or filter |
| --- | --- | --- | --- | --- |
| `wcrs-api-down` | Critical | No ready instance for one minute | `1m` | `/health/ready` fails or `absent(up{job="wcrs-api"} == 1)` (`or max(up) == bool 0`) |
| `wcrs-api-no-active-model` | Critical | No usable active deployment | `1m` | `absent(wcrs_active_model_info == 1)` while `up{job="wcrs-api"} == 1` (paired with `_msg:model_loading_failed`) |
| `wcrs-scoring-rush-review-failed` | High | Failed scoring with `fast_review_required=true` | `0s` | VictoriaLogs: `service:wcrs-api _msg:scoring_failed fast_review_required:true` |
| `wcrs-scoring-error-rate-high` | High | Over 1% failed attempts over 5m (`>= 100` attempts) | `1m` | `(sum(increase(wcrs_scoring_attempts_total{status="error"}[5m])) / sum(increase(wcrs_scoring_attempts_total[5m]))) > 0.01 and sum(increase(wcrs_scoring_attempts_total[5m])) >= 100` |
| `wcrs-api-http-p95-high` | Warning | HTTP p95 above 500 ms for 5m | `5m` | `histogram_quantile(0.95, sum by (le) (rate(wcrs_http_request_duration_seconds_bucket[5m]))) > 0.5` |

### Failed rush review log filter

Scoring failures emit `scoring_failed` with `fast_review_required` (see
[scoring_submissions.py](../src/api/scoring_submissions.py)) instead of adding a
metric label. Because [fluent-bit.conf](../docker/fluent-bit/fluent-bit.conf)
maps `event` to `_msg` (`_msg_field=event,log`), filter VictoriaLogs for
rush-review failures with:

```text
service:wcrs-api _msg:scoring_failed fast_review_required:true
```

## Monitor health alerts

Grafana provisions monitor health rules on startup from
[monitor-health.yaml](../docker/grafana/provisioning/alerting/monitor-health.yaml)
(`folder: Alert rules`, evaluation interval `10s`, `victoriametrics` datasource):

| Rule UID | Severity | Condition | `for` | `noDataState` |
| --- | --- | --- | --- | --- |
| `wcrs-monitor-eval-failed` | High | `(1 - max(wcrs_monitor_evaluation_status)) * on() (sum(wcrs_monitor_evaluations_total) > bool 0) * on() (max(up{job="wcrs-monitor"}) == bool 1) > 0` | `1m` | `OK` |
| `wcrs-monitor-stale-or-missing` | High | `absent(up{job="wcrs-monitor"} == 1) or absent(wcrs_monitor_last_success_timestamp_seconds) or absent(wcrs_monitor_evaluation_interval_seconds) or ((time() - max(wcrs_monitor_last_success_timestamp_seconds)) > bool (2 * max(wcrs_monitor_evaluation_interval_seconds) + 30)) > 0` | `1m` | `Alerting` |

- **Freshness limit**: `2 * wcrs_monitor_evaluation_interval_seconds + 30`
  seconds (`1830 s` / `30.5 min` at the default `MONITOR_INTERVAL_SECONDS=900`),
  allowing one missed or slow evaluation cycle plus scrape lag before alerting.
- **Startup allowance**: both rules require a `1m` pending window (`for: 1m`) so
  cold stack startup (database init, migrations, initial evaluation, and first
  VictoriaMetrics scrape) clears before firing. `wcrs-monitor-eval-failed` also
  gates on `wcrs_monitor_evaluations_total > 0` so pre-evaluation metric
  initialization (`0.0`) never registers as a failure.
- **Insufficient traffic vs failure**: when a read-only evaluation succeeds with
  zero or fewer than `MONITOR_MIN_SAMPLES` submissions, `wcrs_monitor_window_ready`
  stays `0` (`empty` or `collecting`), `wcrs_monitor_evaluation_status` stays `1`,
  and `wcrs_monitor_last_success_timestamp_seconds` refreshes every interval, so
  neither monitor health alert fires.
- **Failure isolation and recovery**: `wcrs-monitor-eval-failed` uses
  `noDataState: OK` so a stopped monitor container triggers only
  `wcrs-monitor-stale-or-missing`. Live scoring on `api` remains unaffected in
  both failure modes, and alerts automatically return to `Normal` once database
  reads succeed or the `monitor` container restarts and completes a healthy
  evaluation.

## Drift alerts

Grafana provisions sustained drift rules on startup from
[drift-alerts.yaml](../docker/grafana/provisioning/alerting/drift-alerts.yaml)
(`folder: Alert rules`, evaluation interval `10s`, `victoriametrics` datasource):

| Rule UID | Severity | Condition | `for` | `noDataState` |
| --- | --- | --- | --- | --- |
| `wcrs-drift-feature-sustained` | Warning | `wcrs_monitor_drifted_features_share >= 0.4` or `max(wcrs_monitor_feature_psi) >= max(wcrs_monitor_psi_high_threshold)` (`0.25` default, `or` union per ready deployment) | `1m` | `OK` |
| `wcrs-drift-prediction-sustained` | Warning | `abs(wcrs_monitor_prediction_high_risk_share_change_pp) >= 10` (with `wcrs_monitor_prediction_baseline_available == 1`) | `1m` | `OK` |

- **Active, ready, successful, fresh window gating**: every drift query
  multiplies by `wcrs_monitor_deployment_active == 1` and
  `wcrs_monitor_window_ready == 1` (matched per `(deployment_id, model_version)`),
  `max(up{job="wcrs-monitor"}) == 1`, `max(wcrs_monitor_evaluation_status) == 1`,
  and freshness
  `(time() - max(wcrs_monitor_last_success_timestamp_seconds)) <= (2 * max(wcrs_monitor_evaluation_interval_seconds) + 30)`
  using `* on() group_left()` so firing alerts preserve `deployment_id`,
  `model_version`, and `dataset_version` labels and never fail during
  multi-deployment rollouts. `noDataState: OK` guarantees `empty`, `collecting`,
  retired, down, failed, stale, or baseline-unavailable windows never fire drift
  alerts.
- **Persistence (`for: 1m`)**: conditions must hold across 6 consecutive `10s`
  Grafana evaluations before firing.
- **KS diagnosis**: when either drift alert fires, open **Drift** in **WCRS
  Overview** and inspect per-feature PSI (`wcrs_monitor_feature_psi`),
  two-sample KS statistic (`wcrs_monitor_feature_ks_statistic`), and KS p-value
  (`wcrs_monitor_feature_ks_pvalue`) across `requested_amount`, `employees`,
  `annual_revenue`, `revenue_per_employee`, and `requested_to_revenue` to
  isolate which input distributions shifted (`p < 0.05`) versus unshifted
  features or small-sample noise.

### Local verification run evidence

An earlier exercise used an isolated local Compose stack (`MONITOR_INTERVAL_SECONDS=5`,
`MONITOR_WINDOW_HOURS=0.025` [`90s`], `MONITOR_MIN_SAMPLES=30`, traffic rate
`4 req/s`, `seed=42`, `shift_factor=2.5`, `retry_rate=0.1`). The
[current exercise](operations.md#localhost-drift-alert-verification-exercise)
uses a 3-minute window with 15-second evaluations and a 200-observation minimum.

| Phase | Observations | Drifted Share | Feature PSI Range | KS Stat / p-value Highlights | High-Risk Change (pp) | Alert Transitions |
| --- | --- | --- | --- | --- | --- | --- |
| Startup / Empty | `0` (`empty`) | `—` | `—` | `—` | `—` | Both `Normal` (`NoData`) |
| Collecting (`15` req) | `15` (`collecting`) | `—` | `—` | `—` | `—` | Both `Normal` after 3 monitor cycles |
| Baseline ramp-up | `61`–`101` (`ready`) | `0.6` | `0.0126`–`0.2210` | `p >= 0.2260` (no true shift) | `0.00 pp` | Feature alert `Pending` ~20s, cleared without firing |
| Baseline steady (`100s`) | `182`–`360` (`ready`) | `0.0` | `0.0168`–`0.0441` | `KS <= 0.0601`, `p >= 0.8351` | `0.00 pp` | **0 false alarms** |
| Shifted (`140s`, `2.5x`) | `359`–`360` (`ready`) | `0.4` | `requested_amount: 1.2106`, `requested_to_revenue: 3.4882`; others `<= 0.0399` | Shifted `KS=0.4283`/`0.7417` (`p=0.0`); others `p >= 0.9677` | `+57.50 pp` (`57.5%` live vs `0.0%` baseline) | Both **fired at +120s** (incl. VM `30s` latency offset + `1m` `for`) |
| Recovery (`160s`, `1.0x`) | `360` (`ready`) | `0.0` | `0.0129`–`0.0285` | `KS <= 0.0745`, `p >= 0.6016` | `0.00 pp` | Feature cleared at **+110s**; Prediction cleared at **+121s** |

### Threshold and duration review notes

All initial thresholds remain unchanged, **subject to review** against production
traffic before adjusting provisioned rules:

- **Keep `MONITOR_MIN_SAMPLES >= 200` in production**: during the local baseline
  ramp-up (`61`–`101` samples), small-sample bin variance pushed
  `drifted_features_share` to `0.6`, whereas `182`–`360` samples stabilized all
  five PSIs below `0.045` (`share=0.0`).
- **Keep initial PSI/prediction thresholds (`0.10`/`0.25`, `0.4` share, `10 pp`)**:
  steady-state baseline produced `0` false alarms and a `2.5x` `requested_amount`
  shift produced decisive separation (`+57.50 pp`, `0.4` share, PSI `> 1.2`).
- **Production `for:` duration**: `1m` prevented small-sample false alarms
  locally; at production `MONITOR_INTERVAL_SECONDS=900` (`15m`), consider
  increasing `for:` to `30m` (two evaluation cycles) after reviewing live cadence.
