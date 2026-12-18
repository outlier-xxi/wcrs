# 07: Verify drift alerts locally

Status: ready-for-human
Blocked by: 01, 04, 05

## What to build

Give operators a repeatable localhost exercise that demonstrates sustained drift alerts firing and clearing as the population changes.

## Acceptance criteria

The checked items cover rule provisioning and the earlier local exercise.

- [x] Provision Grafana rules for sustained feature and prediction drift. Document thresholds and how long each condition must persist. Evaluate only fresh, successful, ready windows and use KS for diagnosis.
- [x] Start Compose first, check API and monitor availability, then start the generator manually. Confirm that a collecting window cannot trigger drift alerts.
- [x] Run baseline traffic through several ready windows. Record sample counts, observed PSI, drifted feature share, high-risk share change and any false alarms against the initial thresholds.
- [x] Increase requested amounts long enough to trigger the expected alerts. Restore normal amounts and verify recovery as shifted observations leave the window. Record firing and recovery times.
- [x] Report any recommended threshold or duration changes with the evidence from the run. Keep threshold changes subject to review.
- [ ] Repeat live verification with the [local demo defaults](../../traffic-generation/spec.md#local-demo-defaults). Confirm that both alerts stay Normal while the window collects observations. Record phase metrics and the firing and recovery times for both alerts.

## Comments

Provisioned `wcrs-drift-feature-sustained` and `wcrs-drift-prediction-sustained` gated on fresh, successful, ready windows in [drift-alerts.yaml](../../../../../docker/grafana/provisioning/alerting/drift-alerts.yaml), verified rule logic in [test_grafana_alerting.py](../../../../../tests/test_grafana_alerting.py), and documented the repeatable localhost exercise, recorded baseline/shifted/recovery metrics, firing and recovery timings, and threshold/duration recommendations subject to review in [observability.md](../../../../observability.md) and [operations.md](../../../../operations.md).

The [recorded run](../../../../observability.md#local-verification-run-evidence) used the earlier 90-second window, 5-second evaluation interval, and 30-observation minimum. Follow the [current exercise](../../../../operations.md#localhost-drift-alert-verification-exercise) for the new settings.
