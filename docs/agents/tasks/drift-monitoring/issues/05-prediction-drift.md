# 05: Track high-risk prediction share

Status: ready-for-agent
Blocked by: 03

## What to build

Let operators compare the live high-risk share with the share predicted by the same Model version on its Reference dataset, even when the baseline is zero.

## Acceptance criteria

- [ ] Compute and retain the reference high-risk share offline for each Model version and dataset pair. Verify that two versions using one dataset can have different baselines.
- [ ] For each ready deployment window, divide successful live high-risk predictions by all successful live predictions. Report the signed percentage-point change from the matching baseline.
- [ ] Show the baseline, live share and change together in Grafana through VictoriaMetrics. Distinguish an unavailable baseline from a measured zero.
- [ ] Test a rise from 0% to 20% as a change of +20 percentage points, a decrease and a rollback. Label these as model predictions, independent of repayment outcomes.
