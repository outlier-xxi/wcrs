# 02 — Repeat local traffic on demand

Status: ready-for-human
Blocked by: None

- [x] Keep default Compose startup idle and the manual CLI bounded.
- [x] Repeat configurable baseline, shifted and recovery traffic through the
  healthy API using the same generator and a read-only Reference dataset.
- [x] Verify repeated cycles and graceful shutdown on an isolated local stack.
- [x] Document [startup and storage impact](../../../../operations.md#recurring-traffic).
- [x] Enable continuous traffic and automatic restarts on dev without relying
  on an untracked local dataset.
