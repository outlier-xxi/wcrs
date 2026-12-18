# 07: Verify drift alerts locally

Status: ready-for-agent
Blocked by: 01, 04, 05

## What to build

Give operators a repeatable localhost exercise that demonstrates sustained drift alerts firing and clearing as the population changes.

## Acceptance criteria

- [ ] Provision Grafana rules for sustained feature and prediction drift. Document thresholds and how long each condition must persist. Evaluate only fresh, successful, ready windows and use KS for diagnosis.
- [ ] Document a short local exercise with explicit window, interval, sample minimum and traffic settings. Start Compose first, check API and monitor availability, then start the generator manually. Confirm that a collecting window cannot trigger drift alerts.
- [ ] Run baseline traffic through several ready windows. Record sample counts, observed PSI, drifted feature share, high-risk share change and any false alarms against the initial thresholds.
- [ ] Increase requested amounts long enough to trigger the expected alerts. Restore normal amounts and verify recovery as shifted observations leave the window. Record firing and recovery times.
- [ ] Report any recommended threshold or duration changes with the evidence from the run. Keep threshold changes subject to review.
