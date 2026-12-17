# Code Conventions

- Settings use Pydantic-settings (`src/common/settings.py`) with a `.env` file for
  local overrides.
- Use the logger from `src/common/log.py` for logging. Use `structlog` library for logging.
- Use async code where appropriate.
- Use typing annotations.
- Use Google style docstring for functions and classes. Be concise.
- Use comments for key steps. Be concise.
- Use ruff as a linter.
- Use SQLAlchemy models with comments for the table and for each column. Be concise. These comments have to be present in related alembic migrations if the model is used in alembic migrations.
- Use single line definitions for SQLAlchemy models. Place `# noqa: E501` at the end of line to skip line breaking by linter.
- Prefer SQLAlchemy Core over SQLAlchemy ORM for SQL operations. Don't use raw SQL.
  PostgreSQL integration tests may use `sa.DDL` for DDL without a built-in
  SQLAlchemy construct, such as database creation, removal and table truncation.
  Use fixed or test-generated identifiers in these statements.
- For PostgreSQL SQLAlchemy models use postgresql types.
- Use alembic for database migrations.

## Database workflow

- Alembic migration state is stored in the `migrations` schema, with the version table named from
`settings.alembic_name` as `migrations.alembic_<name>`.
- Revision IDs are automated sequential numbers. New migration files are named
`<revision_id>_<slug>.py`. Static seed rows for data migrations live under
`migrations/seed_data/`, outside the migration operation files.
