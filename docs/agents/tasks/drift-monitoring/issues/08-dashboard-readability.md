# 08 — Clarify drift and scoring dashboards

Status: ready-for-human
Blocked by: None

The deployed traffic run produced 4,500 predictions and zero scoring errors.
The scoring error chart displayed an empty result, and the drift dashboard
made the ready-window requirements hard to find among per-feature charts.

## Acceptance criteria

- [x] Show recorded scoring totals for the Grafana time range, with a zero for errors when the API was scraped and recorded none.
- [x] Show drift readiness, observation count, monitor schedule, feature PSI, and the prediction baseline together.
- [x] Keep error codes, KS statistics, model identifiers, and monitor logs accessible in diagnostics.

## Verification

The dashboard queries returned 4,500 predictions, 444 replays and zero
scoring errors against the live run. A historical range without API scrapes
returned no error count. Browser preview checks covered both dashboards and
the ready-window metrics on the deployed Grafana data sources.
