# 11 — Fix Grafana dashboard readability and alerting gaps

Status: ready-for-human

Audit of the live Blanco deployment (`http://blanco:13000/`) identified
correctness bugs in drift alert PromQL, unprovisioned service/scoring alerts,
and readability issues across Drift, Scoring, and Service panels.

## Acceptance criteria

- [x] Preserve `deployment_id`, `model_version`, and `dataset_version` labels in drift alerts with `* on() group_left()`, gate on active deployment and monitor scrape health, and avoid multi-deployment execution errors.
- [x] Provision Grafana alert rules for the five documented initial service and scoring alert conditions (`wcrs-api-down`, `wcrs-api-no-active-model`, `wcrs-scoring-error-rate-high`, `wcrs-scoring-rush-review-failed`, `wcrs-api-http-p95-high`).
- [x] Add a side-by-side Feature drift breakdown table (PSI, KS statistic, KS p-value) and ensure all five features remain visible without legend scrolling on PSI and KS charts.
- [x] Fix Y-axis ticks on Drifted feature share, missing-share handling and combined state on Feature drift, idle bargauge styling, HTTP error and scoring attempt legends, and add `p = 0.05` and `500 ms` threshold guides.
- [x] Redeploy Blanco and verify dashboard rendering and all nine alert rules live.

## Verification

Verified with `uv run ruff check`, `uv run python -m pytest`, and live visual
and API checks against the deployed Grafana instance on Blanco. See the
[observability guide](../../../../observability.md).
