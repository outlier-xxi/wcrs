# 12 — Run local metric and log collection in Compose

Status: ready-for-agent
Blocked by: 10, 11

Start API observability with the default Compose stack. See the [service API specification](../spec.md#operational-api).

## Acceptance criteria

- [ ] Add VictoriaMetrics, VictoriaLogs, Fluent Bit and Grafana without an optional profile. Use persistent storage and configurable retention of 30 days for metrics and 14 days for logs.
- [ ] Scrape the internal API metrics endpoint and forward structured API logs to VictoriaLogs. Preserve searchable request IDs. Provision both Grafana data sources.
- [ ] Keep scoring independent of monitoring startup and failures. Document local configuration and keep credentials out of tracked files.

## Verification

Validate Compose configuration, start a clean stack and locate a real request in both backends. Restart storage services and check persistence. Stop monitoring services and confirm live scoring remains available.

## Comments
