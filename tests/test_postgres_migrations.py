"""Verify scoring history across schema revisions in disposable databases."""

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from subprocess import CalledProcessError
from typing import Any, NamedTuple
from uuid import uuid7

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from src.db.models import CompanyDetails, ModelDeployment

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
