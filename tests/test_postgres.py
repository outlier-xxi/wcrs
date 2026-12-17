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
    Application,
    Base,
    Company,
    CompanyDetails,
    Model,
    ModelDeployment,
    ModelVersion,
    Region,
    ScoringResult,
    Sector,
)
from src.prototype.risk_scoring_prototype import score_row
from src.scoring.contracts import HeuristicParams, ModelInput
from src.scoring.heuristic import HeuristicRiskModel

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
        (Application, 0),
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
    """Check all table privileges and try an unauthorized update."""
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
                        "applications",
                        "scoring_results",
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


async def verify_scoring(db: AsyncConnection) -> None:
    """Exercise UUIDs, retry keys, outcomes and the live success index."""
    details_id = await db.scalar(sa.select(CompanyDetails.id).limit(1))
    deployment_id, _ = await active_deployment(db)
    request = sa.insert(Application).values(
        company_details_id=details_id,
        source_system="test",
        idempotency_key=uuid7(),
        request_hash=bytes(32),
        requested_amount=100,
        currency="EUR",
    )
    application_id, public_id = (
        await db.execute(request.returning(Application.id, Application.uuid))
    ).one()
    assert public_id.version == 7
    for invalid in [
        request,
        request.values(idempotency_key=uuid7(), uuid=uuid4()),
        request.values(idempotency_key=uuid4()),
        request.values(idempotency_key=uuid7(), requested_amount=0),
        request.values(idempotency_key=uuid7(), requested_amount=Decimal("NaN")),
    ]:
        with pytest.raises(sa.exc.IntegrityError):
            async with db.begin_nested():
                await db.execute(invalid)
    attempt = sa.insert(ScoringResult).values(
        application_id=application_id,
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


@pytest.mark.parametrize(
    "check", [verify_seed, verify_model, verify_privileges, verify_scoring]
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
