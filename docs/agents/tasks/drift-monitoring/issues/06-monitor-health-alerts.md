# 06: Alert on monitor failures

Status: ready-for-agent
Blocked by: 02

## What to build

Help operators distinguish an unhealthy drift monitor from a healthy monitor waiting for enough Scoring submissions.

## Acceptance criteria

- [ ] Provision Grafana alerts for failed evaluations and for stale or missing monitor results. Document the freshness limit relative to the configured evaluation interval and allow for startup.
- [ ] A successful evaluation with insufficient traffic refreshes the last-success time and leaves the window unready. Verify that this state raises no monitor failure alert.
- [ ] Exercise a failed database read for the monitor and a stopped container separately. Verify that each condition is visible, live scoring continues and alerts clear after healthy evaluations resume.
