# Local traffic generation with Python and HTTPX

Use the [existing Python CLI](../../../../src/monitoring/traffic.py) to test
[drift monitoring](../drift-monitoring/spec.md) and [service monitoring](../../../observability.md)
through the local Business API. Hold the submission rate and Company mix steady
while changing requested amounts. This isolates the effect of the change on
input distributions and high-risk predictions. Capacity testing is out of scope.

## Local demo defaults

| Setting | Target value |
| --- | --- |
| New Scoring submissions per second | `--rate 5` |
| Total duration | `--duration 900` seconds |
| Scenario | `--phase all` with three 300-second phases |
| Sampling and retries | `--seed 42`, `--retry-rate 0.1` |
| Requested amount multiplier | `--shift-factor 2.5` |
| Lookback window | `MONITOR_WINDOW_HOURS=0.05` (3 minutes) |
| Evaluation interval | `MONITOR_INTERVAL_SECONDS=15` |
| Minimum successes per Model deployment | `MONITOR_MIN_SAMPLES=200` |

The shorter window and interval apply only to the local exercise. Keep the
[standard monitor settings](../drift-monitoring/issues/02-monitor-readiness.md)
at 24 hours and 15 minutes. Starting Compose alone generates no traffic.

## Experiment

Sample Applications with replacement from the [Reference dataset](../reference-dataset/spec.md)
used by the Active model. Repeat the same sequence of Companies, Source systems
and planned retries in every phase. Keep one Model deployment throughout.

| Elapsed time | Phase | Requested amount | Expected observation |
| --- | --- | --- | --- |
| 0–5 min | Baseline | Original | Window becomes ready and requested-amount PSI stays low |
| 5–10 min | Shifted | Original × 2.5, rounded half up to cents | Requested-amount PSI rises. Compare the high-risk share with baseline |
| 10–15 min | Recovery | Original | PSI returns toward baseline as shifted results leave the window |

Plan 1,500 new submissions per phase and 4,500 overall. At five successes per
second, an empty window reaches 200 observations in 40 seconds and holds about
900 when full. Each phase allows two minutes of observations after the previous
phase leaves the window. Check actual counts at evaluation time.

## Request and monitoring checks

- Reuse one HTTPX async client. Resolve seeded Companies by Tax ID through the
  Business API and cache their IDs. Send live Scoring submissions with fresh
  external Application IDs and UUIDv7 idempotency keys.
- Retry with the identical payload and key. Company lookups and retries add
  HTTP requests. Each successful submission contributes one drift observation.
- Compare phase summaries with Grafana throughput, latency, HTTP errors,
  idempotency replays and live predictions. Report planned and attempted
  submissions, successes, errors, replays and high-risk share. Omit Tax IDs,
  financial inputs and request bodies from logs.
- Check monitor health separately from window readiness. Compare requested-amount
  PSI and KS only in fresh, successful, ready windows. Record alert transitions
  under [drift issue 07](../drift-monitoring/issues/07-verify-drift-alerts.md).

See [issue 01](issues/01-local-demo-defaults.md) for the default changes and verification.
The [recurring traffic service](issues/02-recurring-traffic.md)
repeats this experiment at two submissions per second by default. Local use
is opt-in. The [dev deployment](../../../operations.md#continuous-traffic-on-dev)
starts it automatically with the shorter monitoring window.

## Run the local demo

Follow the [local setup](../../../build.md) and make the Reference dataset
available in this worktree or supply `--dataset-path` to the CLI. Use an
isolated local stack because the API persists these Scoring submissions.
See the [runbook](../../../operations.md#localhost-drift-alert-verification-exercise)
for port conflicts, the collecting-window check, and Grafana verification.

```bash
MONITOR_WINDOW_HOURS=0.05 MONITOR_INTERVAL_SECONDS=15 MONITOR_MIN_SAMPLES=200 \
  docker compose -p verify-drift up -d --build
```

Export any custom `API_PORT` and `MONITOR_PORT` values before running the
exercise manually. Press Ctrl+C to stop early.

```bash
curl -fsS "http://127.0.0.1:${API_PORT:-8000}/health/ready" &&
  curl -fsS "http://127.0.0.1:${MONITOR_PORT:-8001}/health/ready" &&
  uv run python -m src.monitoring.traffic --base-url "http://127.0.0.1:${API_PORT:-8000}" \
    --phase all --rate 5 --duration 900 --seed 42 --shift-factor 2.5 --retry-rate 0.1
```

Run `docker compose -p verify-drift up -d monitor` without the temporary
overrides to restore the usual monitor settings.
