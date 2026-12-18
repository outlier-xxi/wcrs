# 06: Alert on monitor failures

Status: ready-for-human
Blocked by: 02

## What to build

Help operators distinguish an unhealthy drift monitor from a healthy monitor waiting for enough Scoring submissions.

## Acceptance criteria

- [x] Provision Grafana alerts for failed evaluations and for stale or missing monitor results. Document the freshness limit relative to the configured evaluation interval and allow for startup.
- [x] A successful evaluation with insufficient traffic refreshes the last-success time and leaves the window unready. Verify that this state raises no monitor failure alert.
- [x] Exercise a failed database read for the monitor and a stopped container separately. Verify that each condition is visible, live scoring continues and alerts clear after healthy evaluations resume.

## Comments

Provisioned `wcrs-monitor-eval-failed` and `wcrs-monitor-stale-or-missing` in [monitor-health.yaml](../../../../../docker/grafana/provisioning/alerting/monitor-health.yaml), documented the `2 * wcrs_monitor_evaluation_interval_seconds + 30s` freshness limit and startup allowance in [observability.md](../../../../observability.md), and verified DB read failure/recovery, unready timestamp refresh, and stopped-container alerting in [test_grafana_alerting.py](../../../../../tests/test_grafana_alerting.py) and an isolated Compose stack (`test-wcrs-06`).
