# 03: Detect drift in requested amounts

Status: ready-for-human
Blocked by: 02

## What to build

Show operators how the requested amounts scored by each Model deployment compare with the Reference dataset recorded for its Model version.

## Acceptance criteria

- [x] Build an immutable offline profile for each validated dataset version with its checksum, feature definition, fixed PSI bins and proportions, and sorted observations for KS.
- [x] Resolve each result through its Model deployment to the Model version’s training dataset version. Validate and cache the matching profile from a read-only local mount. Report missing or invalid profiles as evaluation failures.
- [x] For ready windows, compare submitted amounts with the profile using NumPy PSI with consistent empty-bin smoothing and SciPy two-sample KS. Display PSI, KS statistic and p-value per deployment in Grafana through VictoriaMetrics.
- [x] Test identical, shifted and out-of-range amounts, including empty bins. Verify that publishing a profile alone leaves selection unchanged, a deployment can select a new baseline and rollback restores the original baseline in a separate window.

## Comments

Implemented the immutable offline profile builder and validating cache in [profiles.py](../../../../../src/monitoring/profiles.py) and [manifest.py](../../../../../src/monitoring/manifest.py), NumPy PSI and SciPy KS stats in [stats.py](../../../../../src/monitoring/stats.py), deployment baseline resolution and evaluation in [drift.py](../../../../../src/monitoring/drift.py), and mounted [profiles/0.0.1/profile.json](../../../../../profiles/0.0.1/profile.json) read-only in [compose.yaml](../../../../../compose.yaml) with Grafana panels in [drift-overview.json](../../../../../docker/grafana/dashboards/drift-overview.json). Verified in [test_drift_math.py](../../../../../tests/test_drift_math.py), [test_monitor_profiles.py](../../../../../tests/test_monitor_profiles.py), and [test_drift_postgres.py](../../../../../tests/test_drift_postgres.py).
