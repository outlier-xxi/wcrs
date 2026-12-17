"""Run Alembic through asyncpg and number revisions sequentially."""

import asyncio

from alembic import context
from alembic.operations import MigrationScript
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.schema import CreateSchema

from src.common.settings import Settings
from src.db.models import Base


def number_revision(
    migration_context: MigrationContext,
    revision: tuple[str, ...],
    directives: list[MigrationScript],
) -> None:
    """Assign the next number after the current script head."""
    head = ScriptDirectory.from_config(context.config).get_current_head()
    for number, script in enumerate(directives, start=int(head or 0) + 1):
        script.rev_id = f"{number:04d}"


def migrate(connection: Connection, settings: Settings) -> None:
    """Create the version schema and run pending migrations."""
    connection.execute(CreateSchema("migrations", if_not_exists=True))
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        version_table_schema="migrations",
        version_table=f"alembic_{settings.alembic_name}",
        process_revision_directives=number_revision,
    )
    context.run_migrations()


async def main() -> None:
    """Run migrations in a single transaction."""
    settings = Settings()
    engine = create_async_engine(settings.database_url, hide_parameters=True)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(migrate, settings)
    finally:
        await engine.dispose()


asyncio.run(main())
