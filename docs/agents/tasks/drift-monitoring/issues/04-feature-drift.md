# 04: Monitor all five features

Status: ready-for-human
Blocked by: 03

## What to build

Show operators which model inputs and financial ratios have shifted and what fraction of the five features reach or exceed the warning threshold.

## Acceptance criteria

- [x] Add employee count, annual revenue, revenue per employee and requested amount divided by annual revenue to the requested amount analysis. Apply the same transformations to reference and live observations.
- [x] Read the exact Company details linked to each Scoring submission. Test that a newer snapshot cannot change historical values.
- [x] Publish per-feature PSI, KS statistic and p-value for each ready deployment window. Show the five features and the share with PSI at or above the warning threshold in Grafana.
- [x] Start with PSI thresholds of 0.10 for warning and 0.25 for high drift. Test both boundaries and verify that two flagged features yield 40%, even when one exceeds both thresholds. Suppress the aggregate when any feature cannot be evaluated.

## Comments

Expanded shared offline/online feature transformations to all five features in [features.py](../../../../../src/monitoring/features.py), regenerated the 5-feature profile in [profiles/0.0.1/profile.json](../../../../../profiles/0.0.1/profile.json), joined exact `company_details` snapshots and computed `drifted_feature_share` with partial-failure suppression in [drift.py](../../../../../src/monitoring/drift.py) and [stats.py](../../../../../src/monitoring/stats.py), and added panels in [drift-overview.json](../../../../../docker/grafana/dashboards/drift-overview.json). Verified in [test_drift_math.py](../../../../../tests/test_drift_math.py) and [test_drift_postgres.py](../../../../../tests/test_drift_postgres.py).
