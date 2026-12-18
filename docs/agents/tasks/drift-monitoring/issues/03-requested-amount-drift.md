# 03: Detect drift in requested amounts

Status: ready-for-agent
Blocked by: 02

## What to build

Show operators how the requested amounts scored by each Model deployment compare with the Reference dataset recorded for its Model version.

## Acceptance criteria

- [ ] Build an immutable offline profile for each validated dataset version with its checksum, feature definition, fixed PSI bins and proportions, and sorted observations for KS.
- [ ] Resolve each result through its Model deployment to the Model version’s training dataset version. Validate and cache the matching profile from a read-only local mount. Report missing or invalid profiles as evaluation failures.
- [ ] For ready windows, compare submitted amounts with the profile using NumPy PSI with consistent empty-bin smoothing and SciPy two-sample KS. Display PSI, KS statistic and p-value per deployment in Grafana through VictoriaMetrics.
- [ ] Test identical, shifted and out-of-range amounts, including empty bins. Verify that publishing a profile alone leaves selection unchanged, a deployment can select a new baseline and rollback restores the original baseline in a separate window.
