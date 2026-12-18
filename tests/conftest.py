"""Disposable PostgreSQL databases for tests that commit writes."""

import asyncio
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import create_async_engine

from src.common.settings import Settings


class PostgresTestSettings(Settings):
    """Credentials for provisioning disposable migration databases."""

    postgres_password: SecretStr
    migrator_password: SecretStr
    monitor_password: SecretStr | None = None


async def run_database_ddl(url: sa.URL, ddl: sa.DDL) -> None:
    """Run database creation or removal outside a transaction."""
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as db:
            await db.execute(ddl)
    finally:
        await engine.dispose()


@pytest.fixture
def postgres_test_settings() -> PostgresTestSettings:
    """Load the test stack credentials from the environment or local .env."""
    return PostgresTestSettings()


@pytest.fixture
def postgres_database_url(
    postgres_test_settings: PostgresTestSettings,
) -> Iterator[sa.URL]:
    """Provision an empty database owned by the migrator."""
    database = f"wcrs_test_{uuid4().hex}"
    app_url = postgres_test_settings.database_url.set(username="wcrs_app")
    admin_url = app_url.set(
        database="postgres",
        username="postgres",
        password=postgres_test_settings.postgres_password.get_secret_value(),
    )
    asyncio.run(
        run_database_ddl(
            admin_url,
            sa.DDL(
                "CREATE DATABASE %(database)s OWNER wcrs_migrator",
                {"database": database},
            ),
        )
    )
    try:
        yield app_url.set(database=database)
    finally:
        asyncio.run(
            run_database_ddl(
                admin_url, sa.DDL("DROP DATABASE %(database)s", {"database": database})
            )
        )


@pytest.fixture
def run_postgres_migration(
    postgres_database_url: sa.URL, postgres_test_settings: PostgresTestSettings
) -> Callable[[str, str], None]:
    """Provide an Alembic runner for the disposable database.

    Returns:
        A callable `migrate(action, revision)` that runs an Alembic action such
        as upgrade or downgrade to the requested revision as the migrator.
    """
    url = postgres_database_url

    def migrate(action: str, revision: str) -> None:
        """Run the Alembic command and attach its error output on failure.

        Raises:
            subprocess.CalledProcessError: Alembic exited unsuccessfully.
        """
        try:
            subprocess.run(
                [sys.executable, "-m", "alembic", action, revision],
                cwd=Path(__file__).resolve().parents[1],
                env=os.environ
                | {
                    "DB_HOST": str(url.host),
                    "DB_PORT": str(url.port),
                    "DB_NAME": str(url.database),
                    "DB_USER": "wcrs_migrator",
                    "DB_PASSWORD": postgres_test_settings.migrator_password.get_secret_value(),
                },
                capture_output=True,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as error:
            error.add_note(error.stderr)
            raise

    return migrate


@pytest.fixture
def isolated_postgres_database(
    postgres_database_url: sa.URL, run_postgres_migration: Callable[[str, str], None]
) -> sa.URL:
    """Provide an application-role URL to a newly migrated database."""
    run_postgres_migration("upgrade", "head")
    return postgres_database_url


@pytest.fixture
def monitor_role_password(
    postgres_test_settings: PostgresTestSettings,
) -> Iterator[str]:
    """Ensure wcrs_monitor exists for the test and clean up if created transiently."""
    admin_url = postgres_test_settings.database_url.set(
        database="postgres",
        username="postgres",
        password=postgres_test_settings.postgres_password.get_secret_value(),
    )

    async def role_exists() -> bool:
        engine = create_async_engine(admin_url)
        try:
            async with engine.connect() as conn:
                pg_roles = sa.table(
                    "pg_roles", sa.column("rolname", sa.Text()), schema="pg_catalog"
                )
                return bool(
                    await conn.scalar(
                        sa.select(sa.literal(True))
                        .select_from(pg_roles)
                        .where(pg_roles.c.rolname == "wcrs_monitor")
                    )
                )
        finally:
            await engine.dispose()

    created_role = False
    if asyncio.run(role_exists()):
        configured_password = (
            postgres_test_settings.monitor_password.get_secret_value()
            if postgres_test_settings.monitor_password is not None
            else ""
        )
        if not configured_password:
            pytest.skip("wcrs_monitor already exists without MONITOR_PASSWORD in env or .env")
        password = configured_password
    else:
        password = f"mon_{uuid4().hex}"
        asyncio.run(
            run_database_ddl(
                admin_url,
                sa.DDL(f"CREATE ROLE wcrs_monitor LOGIN PASSWORD '{password}'"),
            )
        )
        created_role = True

    try:
        yield password
    finally:
        if created_role:
            asyncio.run(
                run_database_ddl(admin_url, sa.DDL("DROP ROLE IF EXISTS wcrs_monitor"))
            )


@pytest.fixture
def isolated_monitor_database(
    monitor_role_password: str,
    postgres_database_url: sa.URL,
    run_postgres_migration: Callable[[str, str], None],
) -> tuple[sa.URL, sa.URL]:
    """Provide (app_url, monitor_url) for a freshly migrated database with wcrs_monitor."""
    run_postgres_migration("upgrade", "head")
    monitor_url = postgres_database_url.set(
        username="wcrs_monitor",
        password=monitor_role_password,
    )
    return postgres_database_url, monitor_url
