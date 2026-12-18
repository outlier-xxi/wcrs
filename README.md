# Working Capital Risk Scoring

The API classifies a company’s working capital request as `low_risk` or `high_risk`.
The current model checks revenue per employee and the requested amount as a
share of annual revenue. The lender makes the final decision.

PostgreSQL records each assessment with its financial snapshot and model version.
A separate service monitors changes in inputs and predictions.

## Run locally

1. Follow the [database setup guide](docs/build.md#postgresql-18) to generate a local `.env` file.
2. Run `docker compose up -d --build` from the repository root. Compose loads the bundled seed data.
3. Open the [interactive API docs](http://localhost:8000/docs) or [Grafana dashboards](http://localhost:3000).

## Development

```bash
uv sync
uv run ruff check
uv run python -m pytest
```

[System design](DESIGN.md) · [API and model contracts](docs/contracts.md) · [Operations](docs/operations.md)
