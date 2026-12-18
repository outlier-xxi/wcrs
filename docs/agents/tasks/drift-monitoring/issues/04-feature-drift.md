# 04: Monitor all five features

Status: ready-for-agent
Blocked by: 03

## What to build

Show operators which model inputs and financial ratios have shifted and what fraction of the five features reach or exceed the warning threshold.

## Acceptance criteria

- [ ] Add employee count, annual revenue, revenue per employee and requested amount divided by annual revenue to the requested amount analysis. Apply the same transformations to reference and live observations.
- [ ] Read the exact Company details linked to each Scoring submission. Test that a newer snapshot cannot change historical values.
- [ ] Publish per-feature PSI, KS statistic and p-value for each ready deployment window. Show the five features and the share with PSI at or above the warning threshold in Grafana.
- [ ] Start with PSI thresholds of 0.10 for warning and 0.25 for high drift. Test both boundaries and verify that two flagged features yield 40%, even when one exceeds both thresholds. Suppress the aggregate when any feature cannot be evaluated.
