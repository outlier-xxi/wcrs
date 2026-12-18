# 02: Run the monitor in Docker Compose

Status: ready-for-agent
Blocked by: None (can start immediately)

## What to build

Let an operator see how many successful live assessments each Model deployment has accumulated and when its window is ready for drift analysis. Run the monitor in a separate long-lived container, independent of live scoring.

## Acceptance criteria

- [ ] On local Compose startup, the monitor uses SQLAlchemy Core with a dedicated read-only PostgreSQL role. Verify that writes fail and that stopping the monitor leaves live scoring available.
- [ ] Every 15 minutes, count successful live Scoring results in the preceding 24 hours by result time and Model deployment. Require 200 observations per deployment. Make all three settings configurable.
- [ ] Test window boundaries, retries, Reassessments and rollbacks. Each successful submission counts once. Failed attempts, shadow runs, replays and Raw predictions contribute nothing.
- [ ] Serve cached counts, readiness, evaluation status and last successful evaluation time for VictoriaMetrics. Scrapes never initiate queries. Show the empty, collecting and ready states in Grafana, including an Active model with no results.
