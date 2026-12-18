"""Integration checks for an isolated, freshly seeded Compose database."""

import asyncio
import hashlib
import json
import os
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4, uuid7

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from migrations.seed_data import read_rows
from migrations.seed_data.companies import seed_companies
from src.common.settings import Settings
from src.dataset.generate_seed_data import DATASET_DIR
from src.db.deployments import active_deployment
from src.db.models import (
    Base,
    Company,
    CompanyDetails,
    Model,
    ModelDeployment,
    ModelVersion,
    Region,
    ScoringResult,
    ScoringSubmission,
    Sector,
)
from src.prototype.risk_scoring_prototype import score_row
from src.scoring.contracts import HeuristicParams, ModelInput
from src.scoring.heuristic import HeuristicRiskModel
from tests.postgres_helpers import submission_insert

pytestmark = pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a seeded PostgreSQL 18 Compose test database",
)


async def verify_seed(db: AsyncConnection) -> None:
    """Check all seed counts and ensure reruns preserve registry edits."""
    for model, count in [
        (Region, 6),
        (Sector, 5),
        (Company, 139),
        (CompanyDetails, 139),
        (ScoringSubmission, 0),
        (ScoringResult, 0),
        (Model, 1),
        (ModelVersion, 1),
        (ModelDeployment, 1),
    ]:
        assert await db.scalar(sa.select(sa.func.count()).select_from(model)) == count

    codes = await db.scalars(sa.select(Sector.nace_code).join_from(Company, Sector))
    assert Counter(codes) == {"C": 37, "F": 25, "G": 28, "K": 25, "N": 24}
    rows = read_rows("company_details", 139)
    snapshots = (
        await db.execute(
            sa.select(Company.tax_id, CompanyDetails.__table__).join_from(
                Company, CompanyDetails
            )
        )
    ).mappings()
    by_tax_id = {s["tax_id"]: s for s in snapshots}
    for row in rows:
        snapshot = by_tax_id[row["tax_id"]]
        assert snapshot["employees"] == row["employees"]
        assert snapshot["annual_revenue"] == Decimal(row["annual_revenue"])
        ebitda = row["annual_ebitda"]
        assert snapshot["annual_ebitda"] == (Decimal(ebitda) if ebitda else None)
        assert snapshot["currency"] == "EUR"
        assert snapshot["effective_at"] == datetime(2025, 12, 31, tzinfo=UTC)
        assert snapshot["source"] == "seed_data"

    changed = Company.tax_id == rows[0]["tax_id"]
    await db.execute(sa.update(Company).where(changed).values(name="New name"))
    assert await seed_companies(db) == (0, 0)
    assert await db.scalar(sa.select(Company.name).where(changed)) == "New name"

    for table in (Company, CompanyDetails, Model, ModelDeployment):
        uuids = (await db.scalars(sa.select(table.uuid))).all()
        assert len(set(uuids)) == len(uuids)
        assert all(val.version == 7 for val in uuids)


async def verify_model(db: AsyncConnection) -> None:
    """Check the deployed version, artifact digest and prototype parity."""
    _, version = await active_deployment(db)
    assert version.version.version == 7
    assert version.training_dataset_version == "0.0.1"
    assert version.implementation == "src.scoring.heuristic.HeuristicRiskModel"
    params = json.dumps(version.params, sort_keys=True, separators=(",", ":"))
    assert version.artifact_hash == hashlib.sha256(params.encode()).digest()
    model = HeuristicRiskModel(HeuristicParams.model_validate(version.params))
    examples = [
        {"annual_revenue": 400000, "employees": 10, "requested_amount": amount}
        for amount in (80000, 80001)
    ]
    dataset = DATASET_DIR / "dataset.jsonl"
    if dataset.is_file():
        examples.extend(
            json.loads(line, parse_float=Decimal)
            for line in dataset.read_bytes().splitlines()
        )
    for row in examples:
        features = ModelInput.model_validate(
            {key: row[key] for key in ModelInput.model_fields}
        )
        prediction = model.predict(features)
        assert prediction.risk_label == score_row(row)
        assert prediction.risk_score is None


async def verify_privileges(db: AsyncConnection) -> None:
    """Check table privileges and try unauthorized changes to history or registry."""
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
                    sa.select(sa.func.has_table_privilege(table.name, privilege))
                )
                == allowed
            )
    with pytest.raises(sa.exc.DBAPIError, match="permission denied"):
        async with db.begin_nested():
            await db.execute(sa.update(CompanyDetails).values(employees=10))
    for table in (
        ScoringSubmission.__table__,
        ScoringResult.__table__,
        Model.__table__,
        ModelVersion.__table__,
        ModelDeployment.__table__,
    ):
        timestamp_column = (
            table.c.deployed_at
            if table is ModelDeployment.__table__
            else table.c.created_at
        )
        for operation in (
            sa.update(table).values({timestamp_column.name: sa.func.now()}),
            sa.delete(table),
            sa.DDL("TRUNCATE %(table)s").against(table),
        ):
            with pytest.raises(sa.exc.DBAPIError, match="permission denied"):
                async with db.begin_nested():
                    await db.execute(operation)


async def verify_submission_identity(db: AsyncConnection) -> None:
    """Scope retry keys to the source and allow fresh assessments."""
    details_id = (await db.scalars(sa.select(CompanyDetails.id).limit(1))).one()
    request = submission_insert(
        company_details_id=details_id,
        source_system="test",
        external_application_id="42",
        idempotency_key=uuid7(),
    )
    public_id = await db.scalar(request.returning(ScoringSubmission.uuid))
    assert public_id.version == 7
    for reassessment in (
        request.values(idempotency_key=uuid7()),
        request.values(idempotency_key=uuid7(), request_hash=b"a" * 32),
        request.values(source_system="another-source"),
    ):
        assert (
            await db.scalar(reassessment.returning(ScoringSubmission.uuid)) != public_id
        )
    for invalid in [
        request,
        request.values(request_hash=b"b" * 32),
        request.values(external_application_id="43", request_hash=b"b" * 32),
        request.values(idempotency_key=uuid7(), external_application_id=None),
        request.values(idempotency_key=uuid7(), source_system=None),
        request.values(idempotency_key=None),
        request.values(idempotency_key=uuid7(), uuid=uuid4()),
        request.values(idempotency_key=uuid4()),
        request.values(idempotency_key=uuid7(), request_hash=bytes(31)),
        request.values(idempotency_key=uuid7(), request_hash=bytes(33)),
        request.values(idempotency_key=uuid7(), requested_amount=0),
        request.values(idempotency_key=uuid7(), requested_amount=Decimal("NaN")),
        request.values(idempotency_key=uuid7(), currency="eu1"),
    ]:
        with pytest.raises(sa.exc.IntegrityError):
            async with db.begin_nested():
                await db.execute(invalid)


async def verify_scoring(db: AsyncConnection) -> None:
    """Keep distinct snapshots and independent outcomes for two submissions."""
    initial = (
        (
            await db.execute(
                sa.select(CompanyDetails.__table__).order_by(CompanyDetails.id).limit(1)
            )
        )
        .mappings()
        .one()
    )
    revised_id = await db.scalar(
        sa.insert(CompanyDetails)
        .values(
            company_id=initial["company_id"],
            effective_at=datetime(2026, 1, 1, tzinfo=UTC),
            employees=initial["employees"],
            annual_revenue=initial["annual_revenue"] + 1000,
            currency=initial["currency"],
            source="internal",
        )
        .returning(CompanyDetails.id)
    )
    source_system, external_application_id = "test", "42"
    request = submission_insert(
        company_details_id=initial["id"],
        source_system=source_system,
        external_application_id=external_application_id,
        idempotency_key=uuid7(),
    ).returning(ScoringSubmission.id)
    submission_id = await db.scalar(request)
    reassessment_id = await db.scalar(
        request.values(
            idempotency_key=uuid7(),
            company_details_id=revised_id,
            requested_amount=200,
            request_hash=b"c" * 32,
        )
    )
    snapshots = await db.execute(
        sa.select(
            ScoringSubmission.id, CompanyDetails.id, CompanyDetails.annual_revenue
        )
        .join_from(ScoringSubmission, CompanyDetails)
        .where(
            ScoringSubmission.source_system == source_system,
            ScoringSubmission.external_application_id == external_application_id,
        )
        .order_by(ScoringSubmission.id)
    )
    assert snapshots.all() == [
        (submission_id, initial["id"], initial["annual_revenue"]),
        (reassessment_id, revised_id, initial["annual_revenue"] + 1000),
    ]

    deployment_id, _ = await active_deployment(db)
    attempt = sa.insert(ScoringResult).values(
        scoring_submission_id=submission_id,
        model_deployment_id=deployment_id,
        latency_ms=0,
        execution_mode="live",
    )
    error = attempt.values(status="error", error_code="MODEL_TIMEOUT")
    success = attempt.values(status="success", risk_label="low_risk")
    await db.execute(error)
    assert (await db.scalar(success.returning(ScoringResult.uuid))).version == 7
    for mode in ("shadow", "replay"):
        await db.execute(success.values(execution_mode=mode))
    await db.execute(
        success.values(scoring_submission_id=reassessment_id, risk_score=0.25)
    )
    for invalid in [
        success,
        error.values(error_code=None),
        error.values(risk_score=0.1),
        error.values(risk_label="high_risk"),
        success.values(execution_mode="shadow", error_code="200"),
        success.values(execution_mode="shadow", risk_score=float("inf")),
        success.values(execution_mode="replay", risk_label=None),
    ]:
        with pytest.raises(sa.exc.IntegrityError):
            async with db.begin_nested():
                await db.execute(invalid)
    outcomes = await db.execute(
        sa.select(
            ScoringResult.scoring_submission_id,
            ScoringResult.model_deployment_id,
            ScoringResult.execution_mode,
            ScoringResult.status,
            ScoringResult.error_code,
        ).order_by(ScoringResult.id)
    )
    assert outcomes.all() == [
        (submission_id, deployment_id, "live", "error", "MODEL_TIMEOUT"),
        (submission_id, deployment_id, "live", "success", None),
        (submission_id, deployment_id, "shadow", "success", None),
        (submission_id, deployment_id, "replay", "success", None),
        (reassessment_id, deployment_id, "live", "success", None),
    ]


@pytest.mark.parametrize(
    "check",
    [
        verify_seed,
        verify_model,
        verify_privileges,
        verify_submission_identity,
        verify_scoring,
    ],
)
def test_database(check: Callable[[AsyncConnection], Awaitable[None]]) -> None:
    """Roll back every test so the seed database stays reusable."""

    async def run() -> None:
        engine = create_async_engine(Settings().database_url)
        try:
            async with engine.connect() as db:
                await db.begin()
                await check(db)
        finally:
            await engine.dispose()

    asyncio.run(run())
