# 10 — Distinguish model drift from monitor health

Status: ready-for-human

On Blanco, the monitor was healthy while both drift alerts were firing.
The one-hour default missed the recent scoring run. Scrapes and health checks
made the API look busy during idle periods.

## Acceptance criteria

- [x] Show feature drift, the signed high-risk gap and monitor health together.
- [x] Rank features by latest PSI and show the prediction alert limits.
- [x] Explain why drift observations and selected-range scoring totals differ.
- [x] Distinguish idle traffic from unavailable telemetry.
- [x] Keep the existing dashboard UID, alert panel IDs and expandable diagnostics.

## Verification

Checked the [dashboard](../../../../../docker/grafana/dashboards/wcrs-overview.json)
in Grafana with the six-hour scoring run, an idle interval and a range without
scrapes. Checked monitor states and drift boundaries with read-only queries
against VictoriaMetrics. See the [operator guide](../../../../observability.md).
