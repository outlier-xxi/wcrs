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

### Short live demos

On 2026-12-18, each run started with a freshly seeded Compose stack and
Reference dataset `0.0.1`. The CLI ran at five new submissions per second with
seed 42, a 2.5× shift, and a 10% retry probability. The monitor used a 60-second
window (`MONITOR_WINDOW_HOURS=0.0166667`), 5-second evaluations, and a
200-observation minimum. Grafana 13.0.2 states were sampled every five seconds.

| Run | Phase | Successful submissions | Replays | Errors | Ready observations near phase end | Requested-amount PSI | KS statistic | Drifted feature share | High-risk share change |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 min | Baseline | 300 | 31 | 0 | 296 | 0.019 | 0.028 | 0.00 | 0.0 pp |
| 3 min | Shifted | 300 | 31 | 0 | 300 | 1.099 | 0.440 | 0.40 | +55.0 pp |
| 3 min | Recovery | 300 | 31 | 0 | 300 | 0.020 | 0.034 | 0.00 | 0.0 pp |
| 5 min | Baseline | 500 | 47 | 0 | 300 | 0.049 | 0.062 | 0.00 | 0.0 pp |
| 5 min | Shifted | 500 | 47 | 0 | 300 | 1.214 | 0.430 | 0.40 | +57.3 pp |
| 5 min | Recovery | 500 | 47 | 0 | 300 | 0.041 | 0.062 | 0.00 | 0.0 pp |

Both alerts stayed Normal while collecting and during baseline in both runs.
In the 3-minute run, Grafana first showed the feature alert firing at 175
seconds and the prediction alert firing at 180 seconds. The feature alert cleared at 205 seconds with 201 observations
still in the window. The prediction alert cleared at 220 seconds, after the
window returned to collecting. Requested-amount PSI and high-risk share
returned near baseline by the time traffic ended at 180 seconds. The short
run leaves too little time to observe both Grafana alerts clearing while the
window is still ready.

The API committed 900 predictions, served 93 idempotent replays, and averaged
18.6 ms per Scoring POST. The generator made 120 lookups for the 120 sampled
Companies, all during baseline. The 5-minute exercise gives each phase
100 seconds to allow for rolling-window and alert evaluation delays.

In the 5-minute run, Grafana first showed the feature alert firing at 205
seconds and clearing at 285 seconds. The prediction alert fired at 220 seconds
and cleared at 290 seconds. Both cleared during recovery while the window
held 300 observations. The API committed 1,500 predictions and served 141
idempotent replays, with a mean Scoring POST latency of 17.2 ms. The generator
looked up each of the 136 sampled Companies once during baseline. Monitor
evaluations succeeded throughout both runs. The generator and service logs
omitted sampled Tax IDs and sensitive fields.

The 5-minute settings verified firing and recovery within one traffic run.
These results cover the 60-second monitor window. The checkbox above tracks
the separate verification with the 15-minute demo and 3-minute window.
