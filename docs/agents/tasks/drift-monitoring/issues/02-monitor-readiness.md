# 02: Run the monitor in Docker Compose

Status: ready-for-human
Blocked by: None (can start immediately)

## What to build

Let an operator see how many successful live assessments each Model deployment has accumulated and when its window is ready for drift analysis. Run the monitor in a separate long-lived container, independent of live scoring.

## Acceptance criteria

- [x] On local Compose startup, the monitor uses SQLAlchemy Core with a dedicated read-only PostgreSQL role. Verify that writes fail and that stopping the monitor leaves live scoring available.
- [x] Every 15 minutes, count successful live Scoring results in the preceding 24 hours by result time and Model deployment. Require 200 observations per deployment. Make all three settings configurable.
- [x] Test window boundaries, retries, Reassessments and rollbacks. Each successful submission counts once. Failed attempts, shadow runs, replays and Raw predictions contribute nothing.
- [x] Serve cached counts, readiness, evaluation status and last successful evaluation time for VictoriaMetrics. Scrapes never initiate queries. Show the empty, collecting and ready states in Grafana, including an Active model with no results.

## Comments

Added the read-only `wcrs_monitor` role in [roles.sql](../../../../../docker/roles.sql) and [revision 0007](../../../../../migrations/versions/0007_grant_monitor_privileges.py), built the long-lived monitor service in [readiness.py](../../../../../src/monitoring/readiness.py), [metrics.py](../../../../../src/monitoring/metrics.py), and [app.py](../../../../../src/monitoring/app.py), wired the `monitor` container and VictoriaMetrics scrape job in [compose.yaml](../../../../../compose.yaml) and [prometheus.yml](../../../../../docker/victoriametrics/prometheus.yml), and added readiness panels in [drift-overview.json](../../../../../docker/grafana/dashboards/drift-overview.json). Verified in [test_monitor_readiness.py](../../../../../tests/test_monitor_readiness.py), [test_monitor_service.py](../../../../../tests/test_monitor_service.py), [test_postgres_migrations.py](../../../../../tests/test_postgres_migrations.py), [test_compose_monitoring.py](../../../../../tests/test_compose_monitoring.py), and [test_grafana_dashboards.py](../../../../../tests/test_grafana_dashboards.py).
