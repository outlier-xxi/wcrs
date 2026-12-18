# Build

Use python from uv `.venv`. Don't use system python.

## Package management

This project uses [uv](https://docs.astral.sh/uv/) for package management.

```bash
uv sync                    # install runtime + dependencies
uv run python <script>     # run a script
uv run python -m pytest    # run the full test suite
uv add <package>           # add a runtime dependency
```

## PostgreSQL 18

From the repository root, set distinct `POSTGRES_PASSWORD`, `MIGRATOR_PASSWORD`,
`APP_PASSWORD` and `MONITOR_PASSWORD` values in the environment or an ignored `.env` file. For a
new local environment, generate the file once with the following command.

```bash
(umask 077; set -C; printf 'POSTGRES_PASSWORD=%s\nMIGRATOR_PASSWORD=%s\nAPP_PASSWORD=%s\nMONITOR_PASSWORD=%s\n' \
  "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > .env)
```

[Compose](../compose.yaml) binds to localhost on `DB_PORT` (default 5432).
The database initializes roles on the first start of its named volume.
Keep the same credentials when restarting that volume.

The migration image includes the [JSONL seeds](../migrations/seed_data/).
Compose needs no local dataset or CSV.

```bash
docker compose up -d --build
docker compose wait migrate
docker compose logs migrate
```

The `migrate` job runs Alembic once and exits. Revision `0002` seeds regions,
sectors and the initial model. Revision `0003` grants table privileges to
`wcrs_app`. Revision `0004` loads companies and their financial snapshots.
Subsequent starts skip applied revisions. See the
[expected counts](agents/tasks/database-seeding/spec.md).

### Regenerate the initial seeds

Only regeneration needs the [reference dataset](agents/tasks/reference-dataset/spec.md)
under `data/dataset/0.0.1/`. To recreate it from `data/raw_applications.csv`,
run `uv run python src/dataset/generate.py` first.

```bash
uv run python src/dataset/generate_seed_data.py
```

The [generator](../src/dataset/generate_seed_data.py) validates the version,
row count and SHA-256 digest, then writes six JSONL files to
`migrations/seed_data/`. Rebuild the migration image after changing these files.
Use a new migration to update databases that already applied the initial seeds.

### Verification and migrations

Run the PostgreSQL tests only against a fresh, seeded test stack. Set
`POSTGRES_PASSWORD`, `MIGRATOR_PASSWORD`, `APP_PASSWORD`, and `MONITOR_PASSWORD`
in the environment or `.env`. When Compose uses a custom `DB_PORT`, use the
same value for the tests.
The tests against the seeded database use the application role and roll back
their writes. Migration tests create disposable databases with the `postgres`
role, apply revisions as the migrator, and drop each database after the test.

```bash
WCRS_TEST_POSTGRES=1 uv run python -m pytest
docker compose run --rm --no-deps migrate uv run alembic check
```

To generate a migration locally, export `MIGRATOR_PASSWORD` in the shell and run
the following command. Review the generated revision, including column comments,
then rebuild the stack. Alembic assigns sequential revision numbers and stores
the head in `migrations.alembic_wcrs` by default.

```bash
DB_USER=wcrs_migrator DB_PASSWORD="$MIGRATOR_PASSWORD" uv run alembic revision --autogenerate -m short_description
```

## Local observability

`docker compose up -d --build` starts VictoriaMetrics, VictoriaLogs, Fluent Bit
and Grafana alongside PostgreSQL, migrations and the API without an optional
profile. Live scoring remains independent of monitoring availability via
non-blocking async Docker `fluentd` logging and zero Compose startup
dependencies on monitoring services.

```mermaid
flowchart LR
    API["api (:8000)"] -->|"/metrics scrape"| VM["VictoriaMetrics (:8428)"]
    API -->|"async fluentd stdout"| FB["Fluent Bit (:24224)"]
    MON["monitor (:8001)"] -->|"/metrics scrape"| VM
    MON -->|"async fluentd stdout"| FB
    FB -->|"/insert/jsonline"| VL["VictoriaLogs (:9428)"]
    VM --> GF["Grafana (:3000)"]
    VL --> GF
```

All host ports bind to `127.0.0.1` and can be overridden in `.env` or the shell:

| Variable | Default | Purpose |
| --- | --- | --- |
| `API_PORT` | `8000` | Service API host port |
| `MONITOR_PORT` | `8001` | Drift monitor host port |
| `DB_PORT` | `5432` | PostgreSQL host port |
| `VM_PORT` | `8428` | VictoriaMetrics host port |
| `VL_PORT` | `9428` | VictoriaLogs host port |
| `FLUENTBIT_PORT` | `24224` | Fluent Bit forward input host port |
| `GRAFANA_PORT` | `3000` | Grafana UI/API host port |
| `METRICS_RETENTION` | `30d` | VictoriaMetrics `-retentionPeriod` (`vmdata` volume) |
| `LOGS_RETENTION` | `14d` | VictoriaLogs `-retentionPeriod` (`vldata` volume) |
| `GRAFANA_ADMIN_USER` | `admin` | Grafana admin username |
| `GRAFANA_ADMIN_PASSWORD` | `admin` | Grafana admin password (override in ignored `.env`) |

Configuration files live under [docker/victoriametrics/prometheus.yml](../docker/victoriametrics/prometheus.yml),
[docker/fluent-bit/fluent-bit.conf](../docker/fluent-bit/fluent-bit.conf),
[docker/grafana/provisioning/datasources/datasources.yaml](../docker/grafana/provisioning/datasources/datasources.yaml),
and [docker/grafana/provisioning/dashboards/dashboards.yaml](../docker/grafana/provisioning/dashboards/dashboards.yaml).
See [observability](observability.md) for dashboard coverage and initial alert
conditions, [operations](operations.md) for runtime configuration, timeouts,
rollout, recovery, and AWS deployment mapping, and [DESIGN.md](../DESIGN.md)
for the system design overview. Keep non-default credentials in `.env`
(git-ignored), never in tracked files.
