# 01 — Set Python and HTTPX defaults for the local drift exercise

Status: ready-for-agent
Blocked by: None

The [current example](../../../../operations.md#local-traffic-simulation)
plans only 60 new Scoring submissions. An empty deployment window needs 200
successes before the monitor can evaluate drift. Give each phase enough time
to replace the previous observations and collect several evaluations.

## Acceptance criteria

- [ ] Change the Python configuration and CLI defaults from 2 to 5 new submissions per second and from 30 to 900 seconds total. Keep explicit overrides, including `--rate 2 --duration 30` for a smoke test.
- [ ] With `--phase all`, seed 42, retry probability 0.1 and multiplier 2.5, plan 1,500 submissions each for baseline, shifted and recovery. Verify the Company sequence and retry pattern match across phases.
- [ ] Document an opt-in local monitor configuration with a 3-minute window (`MONITOR_WINDOW_HOURS=0.05`), 15-second evaluations and a 200-observation minimum. Preserve standard monitor defaults and manual traffic startup.
- [ ] Test the default CLI and submission plan without waiting 15 minutes or sending live requests. Verify explicit overrides still work.
- [ ] Update the [runbook](../../../../operations.md#local-traffic-simulation) with startup, readiness checks, stopping instructions and the [expected observations](../spec.md#experiment).

## Verification

Run the [traffic generator tests](../../../../../tests/test_traffic_generator.py).
For a local exercise, check API and monitor readiness, then start the generator
manually. Compare phase summaries with the active deployment's observation
count and requested-amount PSI. Allow for evaluation timing and failed requests.

## Comments

An offline check with seed 42 and Reference dataset `0.0.1` gave requested-amount
PSI of 0.011, 1.107 and 0.011 for the last 900 planned submissions of each
successive phase. These values illustrate the expected direction of change.
Live alert verification belongs to [drift issue 07](../../drift-monitoring/issues/07-verify-drift-alerts.md).
