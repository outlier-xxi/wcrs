# 12 — Run local metric and log collection in Compose

Status: ready-for-human
Blocked by: 10, 11

Start API observability with the default Compose stack. See the [service API specification](../spec.md#operational-api).

## Acceptance criteria

- [x] Add VictoriaMetrics, VictoriaLogs, Fluent Bit and Grafana without an optional profile. Use persistent storage and configurable retention of 30 days for metrics and 14 days for logs.
- [x] Scrape the internal API metrics endpoint and forward structured API logs to VictoriaLogs. Preserve searchable request IDs. Provision both Grafana data sources.
- [x] Keep scoring independent of monitoring startup and failures. Document local configuration and keep credentials out of tracked files.

## Verification

Validate Compose configuration, start a clean stack and locate a real request in both backends. Restart storage services and check persistence. Stop monitoring services and confirm live scoring remains available.

## Comments

Added VictoriaMetrics, VictoriaLogs, Fluent Bit, and Grafana services to [compose.yaml](../../../../../compose.yaml) with [prometheus.yml](../../../../../docker/victoriametrics/prometheus.yml), [fluent-bit.conf](../../../../../docker/fluent-bit/fluent-bit.conf), [parsers.conf](../../../../../docker/fluent-bit/parsers.conf), [datasources.yaml](../../../../../docker/grafana/provisioning/datasources/datasources.yaml), and docs in [build.md](../../../../build.md). Verified by [test_compose_monitoring.py](../../../../../tests/test_compose_monitoring.py).
