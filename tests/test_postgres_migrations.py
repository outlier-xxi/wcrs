"""Verify scoring history across schema revisions in disposable databases."""

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CalledProcessError
from typing import Any, NamedTuple
from uuid import uuid4, uuid7

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from src.db.models import Base, CompanyDetails, ModelDeployment

pytestmark = pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 and credentials for the disposable test stack",
)


class HistoryNames(NamedTuple):
    """Names of the submission table and its reference on scoring results."""

    submission_table: str
    result_fk: str


APPLICATION_NAMES = HistoryNames("applications", "application_id")
SUBMISSION_NAMES = HistoryNames("scoring_submissions", "scoring_submission_id")


@asynccontextmanager
async def transaction(url: sa.URL) -> AsyncIterator[AsyncConnection]:
    """Open and close an application-role transaction."""
    engine = create_async_engine(url)
    try:
        async with engine.begin() as db:
            yield db
    finally:
        await engine.dispose()


async def scoring_tables(
    db: AsyncConnection, submission_table: str
) -> tuple[sa.Table, sa.Table]:
    """Reflect the public tables named by a schema revision."""

    def reflect(connection: sa.Connection) -> tuple[sa.Table, sa.Table]:
        metadata = sa.MetaData()
        return (
            sa.Table(submission_table, metadata, autoload_with=connection),
            sa.Table("scoring_results", metadata, autoload_with=connection),
        )

    return await db.run_sync(reflect)


async def insert_history(
    db: AsyncConnection,
    names: HistoryNames,
    external_id: str | None,
) -> None:
    """Record a scoring submission and its result through the existing schema."""
    submissions, results = await scoring_tables(db, names.submission_table)
    details_id = await db.scalar(sa.select(sa.func.min(CompanyDetails.id)))
    deployment_id = await db.scalar(sa.select(sa.func.min(ModelDeployment.id)))
    submission_id = await db.scalar(
        submissions.insert()
        .values(
            company_details_id=details_id,
            source_system="test",
            external_application_id=external_id,
            idempotency_key=uuid7(),
            request_hash=bytes(range(32)),
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
            requested_amount=100,
            currency="EUR",
            fast_review_required=True,
        )
        .returning(submissions.c.id)
    )
    await db.execute(
        results.insert().values(
            {
                names.result_fk: submission_id,
                "model_deployment_id": deployment_id,
                "created_at": datetime(2026, 1, 3, tzinfo=UTC),
                "latency_ms": 12,
                "execution_mode": "live",
                "status": "success",
                "risk_label": "low_risk",
                "risk_score": 0.25,
            }
        )
    )


async def read_history(
    db: AsyncConnection, names: HistoryNames
) -> list[dict[str, Any]]:
    """Read persisted values and follow their snapshot and deployment links."""
    submissions, results = await scoring_tables(db, names.submission_table)
    details = submissions.metadata.tables["company_details"]
    deployments = results.metadata.tables["model_deployments"]
    query = (
        sa.select(
            submissions,
            results,
            details.c.company_id,
            details.c.annual_revenue,
            deployments.c.model_version_id,
        )
        .select_from(submissions.join(results).join(details).join(deployments))
        .set_label_style(sa.LABEL_STYLE_TABLENAME_PLUS_COL)
    )
    history = []
    for row in (await db.execute(query.order_by(results.c.id))).mappings():
        submission = {column.name: row[column] for column in submissions.columns}
        attempt = {column.name: row[column] for column in results.columns}
        attempt["submission"] = attempt.pop(names.result_fk)
        history.append(
            {
                "submission": submission,
                "attempt": attempt,
                "company_id": row[details.c.company_id],
                "annual_revenue": row[details.c.annual_revenue],
                "model_version_id": row[deployments.c.model_version_id],
            }
        )
    return history


async def record_history(
    url: sa.URL, names: HistoryNames, external_id: str | None
) -> list[dict[str, Any]]:
    """Commit a historical row and return its joined values."""
    async with transaction(url) as db:
        await insert_history(db, names, external_id)
        return await read_history(db, names)


async def fetch_history(url: sa.URL, names: HistoryNames) -> list[dict[str, Any]]:
    """Read history using a new application-role connection."""
    async with transaction(url) as db:
        return await read_history(db, names)


def test_populated_upgrade_and_downgrade_preserve_scoring_history(
    postgres_database_url: sa.URL,
    run_postgres_migration: Callable[[str, str], None],
) -> None:
    """Preserve both records and their joined history across revision changes."""
    url = postgres_database_url
    run_postgres_migration("upgrade", "0004")
    original = asyncio.run(record_history(url, APPLICATION_NAMES, "42"))

    run_postgres_migration("upgrade", "head")
    assert asyncio.run(fetch_history(url, SUBMISSION_NAMES)) == original

    run_postgres_migration("downgrade", "0004")
    assert asyncio.run(fetch_history(url, APPLICATION_NAMES)) == original

    async def verify_old_identity() -> None:
        async with transaction(url) as db:
            with pytest.raises(sa.exc.IntegrityError):
                async with db.begin_nested():
                    await insert_history(db, APPLICATION_NAMES, "42")
            await insert_history(db, APPLICATION_NAMES, None)

    asyncio.run(verify_old_identity())


def test_upgrade_refuses_missing_external_application_ids(
    postgres_database_url: sa.URL,
    run_postgres_migration: Callable[[str, str], None],
) -> None:
    """Keep the original schema and history so an operator can supply IDs."""
    url = postgres_database_url
    run_postgres_migration("upgrade", "0004")
    original = asyncio.run(record_history(url, APPLICATION_NAMES, None))

    with pytest.raises(CalledProcessError) as failure:
        run_postgres_migration("upgrade", "head")

    assert "supply genuine upstream IDs" in failure.value.stderr
    assert asyncio.run(fetch_history(url, APPLICATION_NAMES)) == original


def test_downgrade_refuses_repeated_upstream_application(
    isolated_postgres_database: sa.URL,
    run_postgres_migration: Callable[[str, str], None],
) -> None:
    """Keep both submissions and scoring results when downgrade cannot represent them."""
    url = isolated_postgres_database
    asyncio.run(record_history(url, SUBMISSION_NAMES, "42"))
    original = asyncio.run(record_history(url, SUBMISSION_NAMES, "42"))

    with pytest.raises(CalledProcessError) as failure:
        run_postgres_migration("downgrade", "0004")

    assert (
        "multiple submissions for the same upstream Application" in failure.value.stderr
    )
    assert asyncio.run(fetch_history(url, SUBMISSION_NAMES)) == original


@asynccontextmanager
async def migrator_transaction(
    url: sa.URL, postgres_test_settings: Any
) -> AsyncIterator[AsyncConnection]:
    """Open and close a migrator-role transaction."""
    migrator_url = url.set(
        username="wcrs_migrator",
        password=postgres_test_settings.migrator_password.get_secret_value(),
    )
    async with transaction(migrator_url) as db:
        yield db


async def reflect_metadata(db: AsyncConnection) -> sa.MetaData:
    """Reflect all tables visible in the current database schema."""

    def reflect(connection: sa.Connection) -> sa.MetaData:
        metadata = sa.MetaData()
        metadata.reflect(bind=connection)
        return metadata

    return await db.run_sync(reflect)


def run_alembic_check(url: sa.URL, postgres_test_settings: Any) -> None:
    """Assert Alembic detects no metadata drift against Base.metadata."""
    subprocess.run(
        [sys.executable, "-m", "alembic", "check"],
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


def test_0006_backfills_public_uuids_and_matches_metadata(
    postgres_database_url: sa.URL,
    postgres_test_settings: Any,
    run_postgres_migration: Callable[[str, str], None],
) -> None:
    """Backfill unique UUIDv7s on upgrade to 0006, keep history, and match Base."""
    url = postgres_database_url
    run_postgres_migration("upgrade", "0005")

    async def populate_0005() -> tuple[list[dict[str, Any]], int, int]:
        async with migrator_transaction(url, postgres_test_settings) as db:
            tables = (await reflect_metadata(db)).tables
            model_id = await db.scalar(
                tables["models"]
                .insert()
                .values(name="Second test model", family="heuristic")
                .returning(tables["models"].c.id)
            )
            version_id = await db.scalar(
                tables["model_versions"]
                .insert()
                .values(
                    model_id=model_id,
                    implementation="src.scoring.heuristic.HeuristicRiskModel",
                    code_version="b096312b22570259027a8ee147d312bffec8d7ca",
                    params={
                        "revenue_per_employee_floor": "45000",
                        "requested_to_revenue_ceiling": "0.15",
                    },
                    artifact_hash=bytes(range(32)),
                    artifact_format="json",
                    training_dataset_version="0.0.1",
                )
                .returning(tables["model_versions"].c.id)
            )
            deployment_id = await db.scalar(
                tables["model_deployments"]
                .insert()
                .values(model_version_id=version_id)
                .returning(tables["model_deployments"].c.id)
            )
        history = await record_history(url, SUBMISSION_NAMES, "app-0005")
        return history, model_id, deployment_id

    original_history, extra_model_id, extra_deployment_id = asyncio.run(populate_0005())

    run_postgres_migration("upgrade", "head")
    assert asyncio.run(fetch_history(url, SUBMISSION_NAMES)) == original_history

    async def verify_uuids_and_comments() -> None:
        async with transaction(url) as db:
            reflected = await reflect_metadata(db)
            for table_name, expected_min_rows in [
                ("companies", 139),
                ("company_details", 139),
                ("models", 2),
                ("model_deployments", 2),
            ]:
                table = reflected.tables[table_name]
                assert "uuid" in table.c
                assert table.c.uuid.nullable is False
                uuids = (await db.scalars(sa.select(table.c.uuid))).all()
                assert len(uuids) >= expected_min_rows
                assert len(set(uuids)) == len(uuids)
                assert all(val.version == 7 for val in uuids)

            # Verify comments match Base.metadata across all tables and columns.
            for table_name, expected_table in Base.metadata.tables.items():
                actual_table = reflected.tables[table_name]
                assert actual_table.comment == expected_table.comment
                for col in expected_table.columns:
                    assert actual_table.c[col.name].comment == col.comment

            # Verify new insert defaults produce UUIDv7 and constraints reject UUIDv4/dups.
            region_id = await db.scalar(sa.select(reflected.tables["regions"].c.id).limit(1))
            sector_id = await db.scalar(sa.select(reflected.tables["sectors"].c.id).limit(1))
            companies = reflected.tables["companies"]
            details = reflected.tables["company_details"]
            new_company_id, new_company_uuid = (
                await db.execute(
                    companies.insert()
                    .values(
                        tax_id="B99999999",
                        name="Inserted Co",
                        region_id=region_id,
                        sector_id=sector_id,
                    )
                    .returning(companies.c.id, companies.c.uuid)
                )
            ).one()
            assert new_company_uuid.version == 7
            new_details_uuid = await db.scalar(
                details.insert()
                .values(
                    company_id=new_company_id,
                    effective_at=datetime(2026, 2, 1, tzinfo=UTC),
                    employees=10,
                    annual_revenue=100000,
                    currency="EUR",
                    source="internal",
                )
                .returning(details.c.uuid)
            )
            assert new_details_uuid.version == 7

            for bad_insert in (
                companies.insert().values(
                    uuid=uuid4(),
                    tax_id="B99999998",
                    name="Bad UUID Co",
                    region_id=region_id,
                    sector_id=sector_id,
                ),
                companies.insert().values(
                    uuid=new_company_uuid,
                    tax_id="B99999997",
                    name="Dup UUID Co",
                    region_id=region_id,
                    sector_id=sector_id,
                ),
                details.insert().values(
                    uuid=uuid4(),
                    company_id=new_company_id,
                    effective_at=datetime(2026, 2, 2, tzinfo=UTC),
                    employees=5,
                    annual_revenue=50000,
                    currency="EUR",
                    source="internal",
                ),
                details.insert().values(
                    uuid=new_details_uuid,
                    company_id=new_company_id,
                    effective_at=datetime(2026, 2, 3, tzinfo=UTC),
                    employees=5,
                    annual_revenue=50000,
                    currency="EUR",
                    source="internal",
                ),
            ):
                with pytest.raises(sa.exc.IntegrityError):
                    async with db.begin_nested():
                        await db.execute(bad_insert)

            # Verify joins using existing internal keys still work cleanly.
            joined = await db.execute(
                sa.select(
                    reflected.tables["models"].c.uuid,
                    reflected.tables["model_deployments"].c.uuid,
                )
                .select_from(
                    reflected.tables["models"]
                    .join(reflected.tables["model_versions"])
                    .join(reflected.tables["model_deployments"])
                )
                .where(
                    reflected.tables["models"].c.id == extra_model_id,
                    reflected.tables["model_deployments"].c.id == extra_deployment_id,
                )
            )
            model_uuid, deployment_uuid = joined.one()
            assert model_uuid.version == 7
            assert deployment_uuid.version == 7

    asyncio.run(verify_uuids_and_comments())
    run_alembic_check(url, postgres_test_settings)


def test_0006_enforces_unique_model_names(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: Any,
) -> None:
    """Reject duplicate models.name values after upgrading to 0006."""
    url = isolated_postgres_database

    async def check_unique_name() -> None:
        async with migrator_transaction(url, postgres_test_settings) as db:
            models = (await reflect_metadata(db)).tables["models"]
            with pytest.raises(sa.exc.IntegrityError):
                async with db.begin_nested():
                    await db.execute(
                        models.insert().values(
                            name="Working capital risk",
                            family="heuristic",
                        )
                    )

    asyncio.run(check_unique_name())


def test_0006_upgrade_refuses_duplicate_model_names(
    postgres_database_url: sa.URL,
    postgres_test_settings: Any,
    run_postgres_migration: Callable[[str, str], None],
) -> None:
    """Fail cleanly and preserve rows when duplicate models.name rows exist."""
    url = postgres_database_url
    run_postgres_migration("upgrade", "0005")

    async def seed_duplicate_models() -> list[dict[str, Any]]:
        async with migrator_transaction(url, postgres_test_settings) as db:
            models = (await reflect_metadata(db)).tables["models"]
            await db.execute(
                models.insert(),
                [
                    {"name": "Duplicate Model", "family": "heuristic"},
                    {"name": "Duplicate Model", "family": "heuristic"},
                ],
            )
            return [
                dict(row)
                for row in (
                    await db.execute(sa.select(models).order_by(models.c.id))
                ).mappings()
            ]

    async def read_models_0005() -> tuple[list[dict[str, Any]], bool]:
        async with transaction(url) as db:
            models = (await reflect_metadata(db)).tables["models"]
            rows = [
                dict(row)
                for row in (
                    await db.execute(sa.select(models).order_by(models.c.id))
                ).mappings()
            ]
            return rows, "uuid" in models.c

    original_models = asyncio.run(seed_duplicate_models())

    with pytest.raises(CalledProcessError) as failure:
        run_postgres_migration("upgrade", "head")

    assert "Duplicate Model" in failure.value.stderr
    assert "duplicate" in failure.value.stderr.lower()
    current_models, has_uuid = asyncio.run(read_models_0005())
    assert current_models == original_models
    assert has_uuid is False


def test_0006_grants_registry_inserts_and_denies_mutations(
    isolated_postgres_database: sa.URL,
) -> None:
    """Allow wcrs_app INSERT on registry tables while denying updates, deletes, truncates."""
    url = isolated_postgres_database

    async def check_registry_privileges() -> None:
        async with transaction(url) as db:
            for table in Base.metadata.tables.values():
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    allowed = (
                        privilege == "SELECT"
                        or (
                            privilege == "INSERT"
                            and table.name
                            in {
                                "companies",
                                "company_details",
                                "scoring_submissions",
                                "scoring_results",
                                "models",
                                "model_versions",
                                "model_deployments",
                            }
                        )
                        or (privilege == "UPDATE" and table.name == "companies")
                    )
                    assert (
                        await db.scalar(
                            sa.select(
                                sa.func.has_table_privilege(table.name, privilege)
                            )
                        )
                        == allowed
                    )

            tables = (await reflect_metadata(db)).tables
            models = tables["models"]
            versions = tables["model_versions"]
            deployments = tables["model_deployments"]

            model_id, model_uuid = (
                await db.execute(
                    models.insert()
                    .values(name="App inserted model", family="heuristic")
                    .returning(models.c.id, models.c.uuid)
                )
            ).one()
            assert model_uuid.version == 7

            version_id, version_uuid = (
                await db.execute(
                    versions.insert()
                    .values(
                        model_id=model_id,
                        implementation="src.scoring.heuristic.HeuristicRiskModel",
                        code_version="b096312b22570259027a8ee147d312bffec8d7ca",
                        params={
                            "revenue_per_employee_floor": "45000",
                            "requested_to_revenue_ceiling": "0.15",
                        },
                        artifact_hash=bytes(range(32)),
                        artifact_format="json",
                        training_dataset_version="0.0.1",
                    )
                    .returning(versions.c.id, versions.c.version)
                )
            ).one()
            assert version_uuid.version == 7

            deployment_uuid = await db.scalar(
                deployments.insert()
                .values(model_version_id=version_id)
                .returning(deployments.c.uuid)
            )
            assert deployment_uuid.version == 7

            for bad_insert in (
                models.insert().values(
                    uuid=uuid4(), name="Bad model uuid", family="heuristic"
                ),
                models.insert().values(
                    uuid=model_uuid, name="Dup model uuid", family="heuristic"
                ),
                deployments.insert().values(
                    uuid=uuid4(), model_version_id=version_id
                ),
                deployments.insert().values(
                    uuid=deployment_uuid, model_version_id=version_id
                ),
            ):
                with pytest.raises(sa.exc.IntegrityError):
                    async with db.begin_nested():
                        await db.execute(bad_insert)

            for table in (models, versions, deployments):
                if table is models:
                    update_stmt = sa.update(table).values(name="Mutated")
                elif table is versions:
                    update_stmt = sa.update(table).values(artifact_format="pickle")
                else:
                    update_stmt = sa.update(table).values(deployed_at=sa.func.now())
                for operation in (
                    update_stmt,
                    sa.delete(table),
                    sa.DDL("TRUNCATE %(table)s").against(table),
                ):
                    with pytest.raises(sa.exc.DBAPIError, match="permission denied"):
                        async with db.begin_nested():
                            await db.execute(operation)

    asyncio.run(check_registry_privileges())


def test_0006_downgrade_to_0005_restores_schema_and_privileges(
    postgres_database_url: sa.URL,
    postgres_test_settings: Any,
    run_postgres_migration: Callable[[str, str], None],
) -> None:
    """Downgrade cleanly from 0006 to 0005 while preserving records and history."""
    url = postgres_database_url
    run_postgres_migration("upgrade", "0005")
    original_history = asyncio.run(record_history(url, SUBMISSION_NAMES, "app-downgrade"))

    run_postgres_migration("upgrade", "head")
    run_postgres_migration("downgrade", "0005")

    assert asyncio.run(fetch_history(url, SUBMISSION_NAMES)) == original_history

    async def verify_0005_state() -> None:
        async with transaction(url) as db:
            tables = (await reflect_metadata(db)).tables
            for table_name in (
                "companies",
                "company_details",
                "models",
                "model_deployments",
            ):
                assert "uuid" not in tables[table_name].c
            for table_name, col_name in (
                ("scoring_submissions", "uuid"),
                ("scoring_results", "uuid"),
                ("model_versions", "version"),
            ):
                assert col_name in tables[table_name].c
            for table_name in ("models", "model_versions", "model_deployments"):
                assert (
                    await db.scalar(
                        sa.select(sa.func.has_table_privilege(table_name, "SELECT"))
                    )
                    is True
                )
                assert (
                    await db.scalar(
                        sa.select(sa.func.has_table_privilege(table_name, "INSERT"))
                    )
                    is False
                )

        async with migrator_transaction(url, postgres_test_settings) as db:
            models = (await reflect_metadata(db)).tables["models"]
            async with db.begin_nested() as sp:
                await db.execute(
                    models.insert().values(
                        name="Working capital risk", family="heuristic"
                    )
                )
                await sp.rollback()

    asyncio.run(verify_0005_state())

    # Re-upgrading back to head succeeds and matches Base.metadata.
    run_postgres_migration("upgrade", "head")
    run_alembic_check(url, postgres_test_settings)


def test_0007_grants_monitor_select_and_denies_writes(
    monitor_role_password: str,
    postgres_database_url: sa.URL,
    postgres_test_settings: Any,
    run_postgres_migration: Callable[[str, str], None],
) -> None:
    """Grant wcrs_monitor SELECT only on monitoring tables and deny all writes."""
    url = postgres_database_url
    run_postgres_migration("upgrade", "head")
    run_alembic_check(url, postgres_test_settings)

    monitor_url = url.set(username="wcrs_monitor", password=monitor_role_password)
    allowed_select_tables = {
        "models",
        "model_versions",
        "model_deployments",
        "company_details",
        "scoring_submissions",
        "scoring_results",
    }

    async def verify_monitor_privileges() -> None:
        async with transaction(monitor_url) as db:
            for table in Base.metadata.tables.values():
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    expected = privilege == "SELECT" and table.name in allowed_select_tables
                    assert (
                        await db.scalar(
                            sa.select(sa.func.has_table_privilege(table.name, privilege))
                        )
                        is expected
                    ), f"Unexpected {privilege} privilege on {table.name}"

            # Confirm SELECT works on granted tables and fails on excluded tables.
            for table_name in allowed_select_tables:
                table = Base.metadata.tables[table_name]
                await db.scalar(sa.select(sa.func.count()).select_from(table))

            for denied_table_name in ("companies", "regions", "sectors"):
                denied_table = Base.metadata.tables[denied_table_name]
                with pytest.raises(sa.exc.DBAPIError, match="permission denied"):
                    async with db.begin_nested():
                        await db.scalar(
                            sa.select(sa.func.count()).select_from(denied_table)
                        )

            # Confirm writes fail across all monitoring tables.
            reflected = await reflect_metadata(db)
            for operation in (
                sa.insert(reflected.tables["models"]).values(
                    name="Unauthorized monitor model", family="heuristic"
                ),
                sa.update(reflected.tables["models"]).values(name="Mutated"),
                sa.delete(reflected.tables["scoring_results"]),
                sa.DDL("TRUNCATE %(table)s").against(reflected.tables["scoring_results"]),
            ):
                with pytest.raises(sa.exc.DBAPIError, match="permission denied"):
                    async with db.begin_nested():
                        await db.execute(operation)

    asyncio.run(verify_monitor_privileges())

    # Downgrade to 0006 revokes monitor SELECT grants cleanly.
    run_postgres_migration("downgrade", "0006")

    async def verify_revoked_on_downgrade() -> None:
        async with transaction(monitor_url) as db:
            for table_name in allowed_select_tables:
                assert (
                    await db.scalar(
                        sa.select(sa.func.has_table_privilege(table_name, "SELECT"))
                    )
                    is False
                )

    asyncio.run(verify_revoked_on_downgrade())

    # Re-upgrade back to head restores grants and passes alembic check.
    run_postgres_migration("upgrade", "head")
    run_alembic_check(url, postgres_test_settings)
