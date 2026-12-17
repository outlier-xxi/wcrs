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

From the repository root, set distinct `POSTGRES_PASSWORD`, `MIGRATOR_PASSWORD`
and `APP_PASSWORD` values in the environment or an ignored `.env` file. For a
new local environment, generate the file once with the following command.

```bash
(umask 077; set -C; printf 'POSTGRES_PASSWORD=%s\nMIGRATOR_PASSWORD=%s\nAPP_PASSWORD=%s\n' \
  "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > .env)
```

[Compose](../compose.yaml) binds to localhost on `DB_PORT` (default 5432).
The database initializes roles on the first start of its named volume.
Keep the same credentials when restarting that volume.

Supply the [reference dataset](agents/tasks/reference-dataset/spec.md) under
`data/dataset/0.0.1/`. To generate it from `data/raw_applications.csv`, run
`uv run python src/dataset/generate.py`. Neither file set ships in the image.

```bash
docker compose up -d --build
docker compose wait migrate
docker compose logs migrate
```

The `migrate` job runs Alembic once and exits. Revision `0003` grants table
privileges to `wcrs_app`. Revision `0004` calls the
[company loader](../src/dataset/generate_seed_data/) with the dataset mounted
read-only. A validation failure rolls back the pending migrations together.
Keep the mount available for Compose. Subsequent starts skip applied revisions.
See the [expected counts](agents/tasks/database-seeding/spec.md).

### Verification and migrations

Run the PostgreSQL tests only against a fresh, seeded test stack. They use
the application role, roll back test writes and expect the original seed counts.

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
