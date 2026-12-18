# 05: Track high-risk prediction share

Status: ready-for-human
Blocked by: 03

## What to build

Let operators compare the live high-risk share with the share predicted by the same Model version on its Reference dataset, even when the baseline is zero.

## Acceptance criteria

- [x] Compute and retain the reference high-risk share offline for each Model version and dataset pair. Verify that two versions using one dataset can have different baselines.
- [x] For each ready deployment window, divide successful live high-risk predictions by all successful live predictions. Report the signed percentage-point change from the matching baseline.
- [x] Show the baseline, live share and change together in Grafana through VictoriaMetrics. Distinguish an unavailable baseline from a measured zero.
- [x] Test a rise from 0% to 20% as a change of +20 percentage points, a decrease and a rollback. Label these as model predictions, independent of repayment outcomes.

## Comments

Implemented offline `(model_version, dataset_version)` baseline generation and caching in [baselines.py](../../../../../src/monitoring/baselines.py) (including the seeded [0.0.1 baseline](../../../../../profiles/baselines/0.0.1/01a28607-4fe5-7155-bc94-3bc911114feb.json)), live high-risk share and percentage-point evaluation in [predictions.py](../../../../../src/monitoring/predictions.py), availability-distinguishing metrics in [metrics.py](../../../../../src/monitoring/metrics.py), and model-prediction-labeled panels in [drift-overview.json](../../../../../docker/grafana/dashboards/drift-overview.json). Verified in [test_monitor_baselines.py](../../../../../tests/test_monitor_baselines.py) and [test_prediction_drift_postgres.py](../../../../../tests/test_prediction_drift_postgres.py).
