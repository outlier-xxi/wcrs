# 13 — Provision service and scoring dashboards

Status: ready-for-human
Blocked by: 12

Make service health and live scoring behavior visible as soon as Compose starts. See the [service API specification](../spec.md#grafana-dashboards).

## Acceptance criteria

- [x] Provision the service overview with throughput, statuses, latency percentiles, in-flight requests, errors and recent logs. Show queue latency only when a queue exists.
- [x] Provision the scoring overview with active version and deployment, throughput, latency, outcomes, labels, volume by source, error codes and replays. Use submission creation events for new submission counts.
- [x] Keep Raw predictions and replays out of live prediction totals. Document initial alert conditions including the rush review log filter. Omit drift analysis.

## Verification

Exercise normal scoring, replay, raw testing, failure and rollback. Compare panel results with emitted events and metrics. Check fresh provisioning, reload and empty-data behavior.

## Comments

Provisioned [service-overview.json](../../../../../docker/grafana/dashboards/service-overview.json) and [scoring-overview.json](../../../../../docker/grafana/dashboards/scoring-overview.json) via [dashboards.yaml](../../../../../docker/grafana/provisioning/dashboards/dashboards.yaml), with alert conditions documented in [observability.md](../../../../observability.md). Verified by [test_grafana_dashboards.py](../../../../../tests/test_grafana_dashboards.py).
