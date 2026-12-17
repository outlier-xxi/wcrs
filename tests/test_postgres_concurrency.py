"""Verify overlapping scoring writes against a disposable PostgreSQL database."""

import asyncio
import os
from uuid import UUID, uuid7

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from src.db.deployments import active_deployment
from src.db.models import CompanyDetails, ScoringResult, ScoringSubmission

pytestmark = pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a seeded PostgreSQL 18 Compose test database",
)


async def insert_sqlstate(db: AsyncConnection, statement: sa.Insert) -> str | None:
    """Return the SQLSTATE of a rejected insert, or None on success."""
    try:
        await db.execute(statement)
    except sa.exc.IntegrityError as error:
        return error.orig.sqlstate
    return None


async def commit_one_insert(engine: AsyncEngine, statement: sa.Insert) -> UUID:
    """Commit one overlapping insert and verify the other violates uniqueness."""
    first_uuid, second_uuid = uuid7(), uuid7()
    async with (
        engine.connect() as first,
        engine.connect() as second,
        engine.connect() as observer,
    ):
        first_pid = await first.scalar(sa.select(sa.func.pg_backend_pid()))
        second_pid = await second.scalar(sa.select(sa.func.pg_backend_pid()))
        assert first_pid != second_pid

        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            attempts = {
                group.create_task(
                    insert_sqlstate(first, statement.values(uuid=first_uuid))
                ): (first, first_pid, first_uuid),
                group.create_task(
                    insert_sqlstate(second, statement.values(uuid=second_uuid))
                ): (second, second_pid, second_uuid),
            }
            completed, pending = await asyncio.wait(
                attempts, return_when=asyncio.FIRST_COMPLETED
            )
            assert len(completed) == 1, "Both inserts completed before either committed"
            (winner,) = completed
            (contender,) = pending
            assert winner.result() is None

            winner_db, winner_pid, winner_uuid = attempts[winner]
            _, contender_pid, _ = attempts[contender]
            blockers = sa.select(sa.func.pg_blocking_pids(contender_pid))
            # Keep the winner uncommitted until PostgreSQL sees the conflicting insert.
            while winner_pid not in await observer.scalar(blockers):
                assert not contender.done(), "The other insert finished before commit"

            await winner_db.commit()
            assert await contender == "23505"  # unique_violation

    return winner_uuid


def test_concurrent_retries_and_live_scoring(
    isolated_postgres_database: sa.URL,
) -> None:
    """Commit a single retried submission and a single successful live result."""

    async def run() -> None:
        engine = create_async_engine(isolated_postgres_database)
        try:
            async with engine.connect() as reader:
                details_id = (
                    await reader.execute(sa.select(CompanyDetails.id).limit(1))
                ).scalar_one()

            source_system, external_application_id = "test", "42"
            key = uuid7()
            retry = sa.insert(ScoringSubmission).values(
                company_details_id=details_id,
                source_system=source_system,
                external_application_id=external_application_id,
                idempotency_key=key,
                request_hash=bytes(32),
                requested_amount=100,
                currency="EUR",
            )
            submission_uuid = await commit_one_insert(engine, retry)

            async with engine.connect() as reader:
                submissions = await reader.execute(
                    sa.select(
                        ScoringSubmission.id,
                        ScoringSubmission.uuid,
                        ScoringSubmission.company_details_id,
                        ScoringSubmission.external_application_id,
                    ).where(
                        ScoringSubmission.source_system == source_system,
                        ScoringSubmission.idempotency_key == key,
                    )
                )
                submission = submissions.one()
                assert submission.uuid == submission_uuid
                assert submission.company_details_id == details_id
                assert submission.external_application_id == external_application_id
                deployment_id, _ = await active_deployment(reader)

            submission_id = submission.id
            live_success = sa.insert(ScoringResult).values(
                scoring_submission_id=submission_id,
                model_deployment_id=deployment_id,
                execution_mode="live",
                status="success",
                risk_label="low_risk",
                latency_ms=0,
            )
            result_uuid = await commit_one_insert(engine, live_success)

            async with engine.connect() as reader:
                results = await reader.execute(
                    sa.select(
                        ScoringResult.uuid,
                        ScoringResult.scoring_submission_id,
                        ScoringResult.model_deployment_id,
                    ).where(
                        ScoringResult.scoring_submission_id == submission_id,
                        ScoringResult.execution_mode == "live",
                        ScoringResult.status == "success",
                    )
                )
                assert results.all() == [(result_uuid, submission_id, deployment_id)]
        finally:
            await engine.dispose()

    asyncio.run(run())
