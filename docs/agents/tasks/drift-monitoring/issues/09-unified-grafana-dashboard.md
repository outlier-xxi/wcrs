# 09 — Unify the Grafana dashboards

Status: ready-for-agent

Put Drift, Scoring, and Service in one WCRS dashboard with a shared time picker.

## Acceptance criteria

- [x] Show Drift, Scoring, and Service as expanded sections of one scrolling dashboard.
- [x] Provision WCRS Overview at the top level of Grafana's Dashboards.
- [x] Preserve the existing queries and expandable Drift and Scoring diagnostics.
- [x] Keep the monitor health and drift alert links working.

## Verification

Grafana loaded a single dashboard with all 38 original panels. Browser checks
covered all three sections, the shared time range, and the 4,500 predictions from the
traffic run. The four alert rules link to their Drift panels through the
`__dashboardUid__` and `__panelId__` annotations.
