# 01: Build an opt-in traffic generator

Status: ready-for-human
Blocked by: None (can start immediately)

## What to build

Let an operator start reproducible Scoring submissions against the local Business API after the Compose stack is running. Use the same mix of Companies to demonstrate normal traffic, increased requested amounts and recovery.

## Acceptance criteria

- [x] Starting Compose alone generates no traffic. Document how to start and stop a bounded local run with a configurable rate, duration and random seed.
- [x] Sample the Reference dataset, resolve seeded Companies by Tax ID and preserve each Application’s Source system and original amount during baseline and recovery. Make the increase configurable for the shifted phase.
- [x] Give each new Application a unique external ID and each Scoring submission a fresh UUIDv7 idempotency key. Retry the same submission with its original payload and key.
- [x] Verify through the API that repeating a seed reproduces the input sequence and that a retry creates no duplicate success. Summarize successes, errors and high-risk share by phase without logging financial inputs.

## Comments

Implemented the opt-in Typer/httpx traffic CLI in [traffic.py](../../../../../src/monitoring/traffic.py), documented startup/stopping/parameters in [operations.md](../../../../operations.md), and verified seed reproducibility, retry idempotency, phase scaling, and sanitized logging in [test_traffic_generator.py](../../../../../tests/test_traffic_generator.py).
