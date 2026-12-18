"""Tests for Business API live scoring submissions and idempotent retry recovery."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4, uuid7

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.app import create_app
from src.common.settings import Settings
from src.db.models import (
    Company,
    CompanyDetails,
    ModelDeployment,
    ScoringResult,
    ScoringSubmission,
)
from tests.conftest import PostgresTestSettings


def _isolated_settings(url: sa.URL, **overrides: object) -> Settings:
    """Build isolated app settings from a disposable PostgreSQL URL."""
    assert url.host is not None
    assert url.port is not None
    assert url.database is not None
    assert url.username is not None
    assert url.password is not None
    return Settings(
        _env_file=None,
        db_host=url.host,
        db_port=url.port,
        db_name=url.database,
        db_user=url.username,
        db_password=url.password,
        **overrides,
    )


def _unavailable_db_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Build settings pointing at an unreachable database port."""
    monkeypatch.setenv("DB_PASSWORD", "super-secret-password")
    return Settings(_env_file=None, db_port=1, db_pool_timeout=0.05)


@pytest.mark.anyio
async def test_create_scoring_submission_validation_and_unavailable_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate Idempotency-Key UUIDv7, body fields, EUR currency, and DB outage."""
    app = create_app(_unavailable_db_settings(monkeypatch))
    valid_company_id = str(uuid7())
    valid_body = {
        "source_system": "legacy_crm",
        "external_application_id": "APP-00042",
        "company_id": valid_company_id,
        "requested_amount": "120000.00",
        "currency": "EUR",
        "fast_review_required": False,
        "referred_by_partner_channel": False,
    }

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Missing Idempotency-Key header -> 422 VALIDATION_ERROR.
        missing_key = await client.post(
            "/api/v1/business/scoring-submissions",
            json=valid_body,
        )
        assert missing_key.status_code == 422
        assert missing_key.json()["error_code"] == "VALIDATION_ERROR"
        assert missing_key.json()["details"][0]["field"] == "Idempotency-Key"
        assert missing_key.json()["details"][0]["code"] == "FIELD_REQUIRED"

        # Invalid and non-v7 Idempotency-Key headers -> 422 VALIDATION_ERROR.
        for bad_key in ("not-a-uuid", str(uuid4()), ""):
            bad_hdr = await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": bad_key},
                json=valid_body,
            )
            assert bad_hdr.status_code == 422
            assert bad_hdr.json()["error_code"] == "VALIDATION_ERROR"
            assert bad_hdr.json()["details"][0]["field"] == "Idempotency-Key"
            assert bad_hdr.json()["details"][0]["code"] == "INVALID_UUID"

        # Non-positive requested_amount -> 422 VALIDATION_ERROR with MUST_BE_POSITIVE.
        for non_positive in ("0", "0.00", "-0.00", "-50.00"):
            resp = await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": str(uuid7())},
                json={**valid_body, "requested_amount": non_positive},
            )
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "VALIDATION_ERROR"
            assert resp.json()["details"] == [
                {
                    "field": "requested_amount",
                    "code": "MUST_BE_POSITIVE",
                    "message": "Value must be greater than zero.",
                }
            ]

        # Invalid request payloads -> 422 VALIDATION_ERROR without echoing input.
        invalid_payloads: list[dict[str, object]] = [
            {**valid_body, "source_system": "unknown_source"},
            {**valid_body, "external_application_id": "   "},
            {**valid_body, "external_application_id": "A" * 129},
            {**valid_body, "external_application_id": 12345},
            {**valid_body, "company_id": "not-a-uuid"},
            {**valid_body, "requested_amount": 120000},
            {**valid_body, "requested_amount": "1.2e5"},
            {**valid_body, "requested_amount": "100.123"},
            {**valid_body, "requested_amount": "1,000.00"},
            {**valid_body, "currency": "eur"},
            {**valid_body, "currency": "EU"},
            {**valid_body, "fast_review_required": "true"},
            {**valid_body, "fast_review_required": 1},
            {**valid_body, "fast_review_required": None},
            {**valid_body, "referred_by_partner_channel": "false"},
            {**valid_body, "referred_by_partner_channel": 0},
            {**valid_body, "referred_by_partner_channel": None},
            {**valid_body, "company_details_id": "not-a-uuid"},
            {**valid_body, "unexpected_extra": "secret-leak"},
        ]
        for payload in invalid_payloads:
            resp = await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": str(uuid7())},
                json=payload,
            )
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "VALIDATION_ERROR"
            assert "secret-leak" not in resp.text

        # Non-EUR 3-letter currency -> 422 UNSUPPORTED_CURRENCY.
        usd_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={**valid_body, "currency": "USD"},
        )
        assert usd_resp.status_code == 422
        assert usd_resp.json() == {
            "error_code": "UNSUPPORTED_CURRENCY",
            "error_message": "Only EUR is supported.",
            "request_id": usd_resp.headers["X-Request-ID"],
            "retryable": False,
            "details": [],
        }

        # Valid request against unavailable DB -> 503 DATABASE_UNAVAILABLE without secrets.
        db_down = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json=valid_body,
        )
        assert db_down.status_code == 503
        assert db_down.json()["error_code"] == "DATABASE_UNAVAILABLE"
        assert db_down.json()["retryable"] is True
        assert "super-secret-password" not in db_down.text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_live_scoring_happy_path_rejections_snapshots_and_reassessment(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: PostgresTestSettings,
) -> None:
    """Rejections write nothing; valid submissions score 201 using automatic or explicit snapshots."""
    app = create_app(_isolated_settings(isolated_postgres_database))
    seeded_version_id = "01a28607-4fe5-7155-bc94-3bc911114feb"

    async def _db_counts() -> tuple[int, int]:
        async with app.state.db_engine.connect() as conn:
            sub_count = await conn.scalar(sa.select(sa.func.count()).select_from(ScoringSubmission))
            res_count = await conn.scalar(sa.select(sa.func.count()).select_from(ScoringResult))
            assert sub_count is not None
            assert res_count is not None
            return int(sub_count), int(res_count)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # 1. Unknown company -> 404 COMPANY_NOT_FOUND, writes nothing.
        missing_company = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-NO-COMP",
                "company_id": str(uuid7()),
                "requested_amount": "10000.00",
                "currency": "EUR",
            },
        )
        assert missing_company.status_code == 404
        assert missing_company.json()["error_code"] == "COMPANY_NOT_FOUND"
        assert await _db_counts() == (0, 0)

        # Register two companies to test snapshot errors & isolation.
        company_a = (
            await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B88001122",
                    "name": "Scoring Alpha SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            )
        ).json()["company_id"]
        company_b = (
            await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B88001133",
                    "name": "Scoring Beta SL",
                    "ine_community_code": "09",
                    "nace_code": "C",
                },
            )
        ).json()["company_id"]

        # 2. Company without effective details -> 409 COMPANY_DETAILS_MISSING, writes nothing.
        no_details = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-NO-DET",
                "company_id": company_a,
                "requested_amount": "10000.00",
                "currency": "EUR",
            },
        )
        assert no_details.status_code == 409
        assert no_details.json()["error_code"] == "COMPANY_DETAILS_MISSING"
        assert await _db_counts() == (0, 0)

        # Add future snapshot and other-company snapshot.
        future_ts = (datetime.now(UTC) + timedelta(days=5)).replace(microsecond=0)
        future_snap = (
            await client.post(
                f"/api/v1/business/companies/{company_a}/details",
                json={
                    "effective_at": future_ts.isoformat().replace("+00:00", "Z"),
                    "employees": 25,
                    "annual_revenue": "1500000.00",
                    "currency": "EUR",
                },
            )
        ).json()["snapshot_id"]
        other_snap = (
            await client.post(
                f"/api/v1/business/companies/{company_b}/details",
                json={
                    "effective_at": "2025-01-01T00:00:00Z",
                    "employees": 25,
                    "annual_revenue": "1500000.00",
                    "currency": "EUR",
                },
            )
        ).json()["snapshot_id"]

        # Future snapshot selected implicitly -> 409 COMPANY_DETAILS_MISSING.
        only_future = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-FUTURE-AUTO",
                "company_id": company_a,
                "requested_amount": "10000.00",
                "currency": "EUR",
            },
        )
        assert only_future.status_code == 409
        assert only_future.json()["error_code"] == "COMPANY_DETAILS_MISSING"

        # Future snapshot selected explicitly -> 422 COMPANY_DETAILS_NOT_EFFECTIVE.
        future_explicit = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-FUTURE-EXP",
                "company_id": company_a,
                "requested_amount": "10000.00",
                "currency": "EUR",
                "company_details_id": future_snap,
            },
        )
        assert future_explicit.status_code == 422
        assert future_explicit.json()["error_code"] == "COMPANY_DETAILS_NOT_EFFECTIVE"

        # Unknown or other-company snapshot -> 404 COMPANY_DETAILS_NOT_FOUND.
        for bad_snap in (str(uuid7()), other_snap):
            not_found_snap = await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": str(uuid7())},
                json={
                    "source_system": "legacy_crm",
                    "external_application_id": "APP-BAD-SNAP",
                    "company_id": company_a,
                    "requested_amount": "10000.00",
                    "currency": "EUR",
                    "company_details_id": bad_snap,
                },
            )
            assert not_found_snap.status_code == 404
            assert not_found_snap.json()["error_code"] == "COMPANY_DETAILS_NOT_FOUND"
        assert await _db_counts() == (0, 0)

        # 2.5. No active deployment -> 503 MODEL_UNAVAILABLE, writes nothing (then re-deploy).
        migrator_url = isolated_postgres_database.set(
            username="wcrs_migrator",
            password=postgres_test_settings.migrator_password.get_secret_value(),
        )
        migrator_engine = create_async_engine(migrator_url)
        try:
            async with migrator_engine.begin() as mconn:
                await mconn.execute(sa.delete(ModelDeployment))
        finally:
            await migrator_engine.dispose()

        no_model = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-NO-MODEL",
                "company_id": company_a,
                "requested_amount": "10000.00",
                "currency": "EUR",
            },
        )
        assert no_model.status_code == 503
        assert no_model.json()["error_code"] == "MODEL_UNAVAILABLE"
        assert await _db_counts() == (0, 0)

        redeploy = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": seeded_version_id,
                "expected_active_deployment_id": None,
            },
        )
        assert redeploy.status_code == 201

        # Add two past snapshots for company_a: early (low revenue) and latest (high revenue).
        # Seeded model: floor=40000/emp, ceiling=0.20*revenue.
        early_snap = (
            await client.post(
                f"/api/v1/business/companies/{company_a}/details",
                json={
                    "effective_at": "2024-01-01T00:00:00Z",
                    "employees": 25,
                    "annual_revenue": "500000.00",
                    "currency": "EUR",
                },
            )
        ).json()["snapshot_id"]
        latest_snap = (
            await client.post(
                f"/api/v1/business/companies/{company_a}/details",
                json={
                    "effective_at": "2025-06-01T00:00:00Z",
                    "employees": 25,
                    "annual_revenue": "1500000.00",
                    "currency": "EUR",
                },
            )
        ).json()["snapshot_id"]

        # 3. Valid submission with automatic snapshot selection -> 201 low_risk, trimmed case-preserved ID.
        k1 = str(uuid7())
        resp1 = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k1},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "  App-Mixed-01  ",
                "company_id": company_a,
                "requested_amount": "250000.00",
                "currency": "EUR",
            },
        )
        assert resp1.status_code == 201
        body1 = resp1.json()
        assert UUID(body1["submission_id"]).version == 7
        assert UUID(body1["result_id"]).version == 7
        assert body1["external_application_id"] == "App-Mixed-01"
        assert body1["source_system"] == "legacy_crm"
        assert body1["risk_label"] == "low_risk"
        assert body1["risk_score"] is None
        assert body1["model_version"] == seeded_version_id
        assert body1["scored_at"].endswith("Z")
        assert await _db_counts() == (1, 1)

        # Verify persisted snapshot FK is latest_snap.
        async with app.state.db_engine.connect() as conn:
            sub_row = (
                await conn.execute(
                    sa.select(CompanyDetails.uuid, ScoringSubmission.fast_review_required)
                    .select_from(ScoringSubmission)
                    .join(CompanyDetails, ScoringSubmission.company_details_id == CompanyDetails.id)
                    .where(ScoringSubmission.uuid == UUID(body1["submission_id"]))
                )
            ).one()
            assert str(sub_row.uuid) == latest_snap
            assert sub_row.fast_review_required is False

        # 4. Reassessment (new key, same application, explicit early_snap) -> 201 high_risk!
        resp2 = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "App-Mixed-01",
                "company_id": company_a,
                "requested_amount": "250000.00",
                "currency": "EUR",
                "fast_review_required": True,
                "referred_by_partner_channel": True,
                "company_details_id": early_snap,
            },
        )
        assert resp2.status_code == 201
        body2 = resp2.json()
        assert body2["submission_id"] != body1["submission_id"]
        assert body2["result_id"] != body1["result_id"]
        assert body2["risk_label"] == "high_risk"
        assert await _db_counts() == (2, 2)

        # 5. Same Idempotency-Key on a different source_system is independent -> 201.
        resp3 = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k1},
            json={
                "source_system": "manual_entry",
                "external_application_id": "App-Mixed-01",
                "company_id": company_b,
                "requested_amount": "50000.00",
                "currency": "EUR",
            },
        )
        assert resp3.status_code == 201
        assert resp3.json()["submission_id"] != body1["submission_id"]
        assert await _db_counts() == (3, 3)

        # 6. Non-EUR snapshot stored in DB -> 422 UNSUPPORTED_CURRENCY, writes nothing.
        async with app.state.db_engine.begin() as conn:
            company_b_pk = await conn.scalar(
                sa.select(Company.id).where(Company.uuid == UUID(company_b))
            )
            usd_snap = (
                await conn.execute(
                    sa.insert(CompanyDetails)
                    .values(
                        company_id=company_b_pk,
                        effective_at=datetime(2026, 1, 1, tzinfo=UTC),
                        employees=10,
                        annual_revenue=Decimal("500000.00"),
                        currency="USD",
                        source="internal",
                    )
                    .returning(CompanyDetails.uuid)
                )
            ).scalar_one()

        non_eur_snap = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-USD-SNAP",
                "company_id": company_b,
                "requested_amount": "10000.00",
                "currency": "EUR",
                "company_details_id": str(usd_snap),
            },
        )
        assert non_eur_snap.status_code == 422
        assert non_eur_snap.json()["error_code"] == "UNSUPPORTED_CURRENCY"
        assert await _db_counts() == (3, 3)


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_idempotency_replay_hash_normalization_conflict_and_application_company(
    isolated_postgres_database: sa.URL,
) -> None:
    """Replay stored prediction 200 across snapshot/model changes; enforce hash and company conflicts."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        company_a = (
            await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B88002211",
                    "name": "Idem Alpha SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            )
        ).json()["company_id"]
        company_b = (
            await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B88002222",
                    "name": "Idem Beta SL",
                    "ine_community_code": "09",
                    "nace_code": "C",
                },
            )
        ).json()["company_id"]

        snap_a1 = (
            await client.post(
                f"/api/v1/business/companies/{company_a}/details",
                json={
                    "effective_at": "2025-01-01T00:00:00Z",
                    "employees": 25,
                    "annual_revenue": "1500000.00",
                    "currency": "EUR",
                },
            )
        ).json()["snapshot_id"]
        await client.post(
            f"/api/v1/business/companies/{company_b}/details",
            json={
                "effective_at": "2025-01-01T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
        )

        # 1. Initial submission using unformatted "1000", trimmed external ID, and omitted defaults.
        key = str(uuid7())
        first = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "  APP-NORM-1 ",
                "company_id": company_a,
                "requested_amount": "1000",
                "currency": "EUR",
            },
        )
        assert first.status_code == 201
        first_body = first.json()

        # 2. Append a newer negative-revenue snapshot AND deploy a stricter model version.
        await client.post(
            f"/api/v1/business/companies/{company_a}/details",
            json={
                "effective_at": "2026-01-01T00:00:00Z",
                "employees": 25,
                "annual_revenue": "-500.00",
                "currency": "EUR",
            },
        )
        active = (await client.get("/api/v1/scoring/model-deployments/active")).json()
        v2 = (
            await client.post(
                "/api/v1/scoring/model-versions",
                json={
                    "model_id": active["model_id"],
                    "implementation": "heuristic_v1",
                    "training_dataset_version": "0.0.2",
                    "params": {
                        "revenue_per_employee_floor": "999999",
                        "requested_to_revenue_ceiling": "0.01",
                    },
                },
            )
        ).json()
        await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": v2["version_id"],
                "expected_active_deployment_id": active["deployment_id"],
            },
        )

        # 3. Replay with normalized money "1000.00", explicit false defaults, and explicit null company_details_id.
        # Must resolve BEFORE current snapshot/model lookup and return 200 with exact stored prediction.
        replay = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-NORM-1",
                "company_id": company_a,
                "requested_amount": "1000.00",
                "currency": "EUR",
                "fast_review_required": False,
                "referred_by_partner_channel": False,
                "company_details_id": None,
            },
        )
        assert replay.status_code == 200
        assert replay.json() == first_body

        # 4. Same key with any changed field -> 409 IDEMPOTENCY_CONFLICT.
        conflicts = [
            {"requested_amount": "1000.01"},
            {"external_application_id": "app-norm-1"},
            {"company_id": company_b},
            {"fast_review_required": True},
            {"referred_by_partner_channel": True},
            {"company_details_id": snap_a1},
        ]
        for override in conflicts:
            conflict_resp = await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": key},
                json={
                    "source_system": "legacy_crm",
                    "external_application_id": "APP-NORM-1",
                    "company_id": company_a,
                    "requested_amount": "1000.00",
                    "currency": "EUR",
                    **override,
                },
            )
            assert conflict_resp.status_code == 409
            assert conflict_resp.json()["error_code"] == "IDEMPOTENCY_CONFLICT"

        # 5. Fresh key for same (source_system, external_application_id) with a different company -> 409 APPLICATION_COMPANY_CONFLICT.
        company_conflict = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-NORM-1",
                "company_id": company_b,
                "requested_amount": "1000.00",
                "currency": "EUR",
            },
        )
        assert company_conflict.status_code == 409
        assert company_conflict.json()["error_code"] == "APPLICATION_COMPANY_CONFLICT"

        # Same external_application_id under a DIFFERENT source_system may use company_b -> 201.
        other_source = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "new_partner_feed",
                "external_application_id": "APP-NORM-1",
                "company_id": company_b,
                "requested_amount": "1000.00",
                "currency": "EUR",
            },
        )
        assert other_source.status_code == 201

        # Verify only 2 submissions and 2 results were persisted.
        async with app.state.db_engine.connect() as conn:
            sub_count = await conn.scalar(sa.select(sa.func.count()).select_from(ScoringSubmission))
            res_count = await conn.scalar(sa.select(sa.func.count()).select_from(ScoringResult))
            assert sub_count == 2
            assert res_count == 2


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_failure_persistence_replay_vs_retry_timeout_and_crash_recovery(
    isolated_postgres_database: sa.URL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover MODEL_INPUT_INVALID, execution/output failures, MODEL_TIMEOUT, deployment switch, and crash recovery."""
    import time

    from src.scoring.contracts import ModelInput, ModelOutput

    app = create_app(_isolated_settings(isolated_postgres_database, model_timeout=0.05))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        company_id = (
            await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B88003311",
                    "name": "Recovery SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            )
        ).json()["company_id"]

        # 1. Zero-revenue snapshot -> MODEL_INPUT_INVALID (422, permanent), persisted and replayed.
        zero_snap = (
            await client.post(
                f"/api/v1/business/companies/{company_id}/details",
                json={
                    "effective_at": "2025-01-01T00:00:00Z",
                    "employees": 20,
                    "annual_revenue": "0.00",
                    "currency": "EUR",
                },
            )
        ).json()["snapshot_id"]

        k_invalid_input = str(uuid7())
        invalid_payload = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-ZERO-REV",
            "company_id": company_id,
            "requested_amount": "10000.00",
            "currency": "EUR",
        }
        bad_input_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_invalid_input},
            json=invalid_payload,
        )
        assert bad_input_resp.status_code == 422
        assert bad_input_resp.json()["error_code"] == "MODEL_INPUT_INVALID"
        assert bad_input_resp.json()["retryable"] is False

        # Append a valid positive snapshot: retrying the SAME key must still replay 422 without re-scoring.
        pos_snap = (
            await client.post(
                f"/api/v1/business/companies/{company_id}/details",
                json={
                    "effective_at": "2025-06-01T00:00:00Z",
                    "employees": 20,
                    "annual_revenue": "1000000.00",
                    "currency": "EUR",
                },
            )
        ).json()["snapshot_id"]

        replayed_invalid = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_invalid_input},
            json=invalid_payload,
        )
        assert replayed_invalid.status_code == 422
        assert replayed_invalid.json()["error_code"] == "MODEL_INPUT_INVALID"

        async with app.state.db_engine.connect() as conn:
            sub_pk = await conn.scalar(
                sa.select(ScoringSubmission.id).where(
                    ScoringSubmission.idempotency_key == UUID(k_invalid_input)
                )
            )
            attempts = (
                (
                    await conn.execute(
                        sa.select(
                            ScoringResult.status,
                            ScoringResult.error_code,
                            ScoringResult.error_message,
                        ).where(ScoringResult.scoring_submission_id == sub_pk)
                    )
                )
                .mappings()
                .all()
            )
            assert len(attempts) == 1
            assert attempts[0]["status"] == "error"
            assert attempts[0]["error_code"] == "MODEL_INPUT_INVALID"

        # Fresh reassessment key succeeds using pos_snap -> 201.
        reassess = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json=invalid_payload,
        )
        assert reassess.status_code == 201

        # 2. MODEL_EXECUTION_FAILED (500, permanent) -> safe diagnostic, no secret leak, replayed.
        class ExplodingModel:
            def predict(self, features: ModelInput) -> ModelOutput:
                raise RuntimeError("INTERNAL_SECRET_STACK_DETAIL")

        async def _pinned_exploding(conn: object, cache: object, **kwargs: object) -> object:
            from src.api.deployments import PinnedDeployment

            active = await _get_current_active(conn)
            return PinnedDeployment(
                deployment_internal_id=active[0],
                deployment_uuid=active[1],
                version_uuid=active[2],
                model=ExplodingModel(),
            )

        async def _get_current_active(conn: sa.ext.asyncio.AsyncConnection) -> tuple[int, UUID, UUID]:
            from src.db.deployments import get_active_deployment

            rec = await get_active_deployment(conn)
            assert rec is not None
            return rec.deployment_id, rec.deployment_uuid, rec.version.version

        monkeypatch.setattr("src.api.scoring_submissions.resolve_active_deployment", _pinned_exploding)
        k_exec_fail = str(uuid7())
        exec_fail_payload = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-EXEC-FAIL",
            "company_id": company_id,
            "requested_amount": "10000.00",
            "currency": "EUR",
        }
        exec_fail_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_exec_fail},
            json=exec_fail_payload,
        )
        assert exec_fail_resp.status_code == 500
        assert exec_fail_resp.json()["error_code"] == "MODEL_EXECUTION_FAILED"
        assert "INTERNAL_SECRET_STACK_DETAIL" not in exec_fail_resp.text

        # Even after restoring healthy model, permanent failure replays without re-scoring.
        monkeypatch.undo()
        exec_replay = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_exec_fail},
            json=exec_fail_payload,
        )
        assert exec_replay.status_code == 500
        assert exec_replay.json()["error_code"] == "MODEL_EXECUTION_FAILED"

        async with app.state.db_engine.connect() as conn:
            exec_sub_pk = await conn.scalar(
                sa.select(ScoringSubmission.id).where(
                    ScoringSubmission.idempotency_key == UUID(k_exec_fail)
                )
            )
            exec_rows = (
                (
                    await conn.execute(
                        sa.select(ScoringResult.error_code, ScoringResult.error_message).where(
                            ScoringResult.scoring_submission_id == exec_sub_pk
                        )
                    )
                )
                .mappings()
                .all()
            )
            assert len(exec_rows) == 1
            assert exec_rows[0]["error_code"] == "MODEL_EXECUTION_FAILED"
            assert "INTERNAL_SECRET_STACK_DETAIL" not in (exec_rows[0]["error_message"] or "")

        # 3. MODEL_OUTPUT_INVALID (500, permanent) -> invalid NaN score rejected & replayed.
        class InvalidOutputModel:
            def predict(self, features: ModelInput) -> ModelOutput:
                return ModelOutput.model_construct(risk_label="low_risk", risk_score=float("nan"))

        async def _pinned_bad_output(conn: object, cache: object, **kwargs: object) -> object:
            from src.api.deployments import PinnedDeployment

            active = await _get_current_active(conn)
            return PinnedDeployment(
                deployment_internal_id=active[0],
                deployment_uuid=active[1],
                version_uuid=active[2],
                model=InvalidOutputModel(),
            )

        monkeypatch.setattr("src.api.scoring_submissions.resolve_active_deployment", _pinned_bad_output)
        k_out_fail = str(uuid7())
        out_fail_payload = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-OUT-FAIL",
            "company_id": company_id,
            "requested_amount": "10000.00",
            "currency": "EUR",
        }
        out_fail_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_out_fail},
            json=out_fail_payload,
        )
        assert out_fail_resp.status_code == 500
        assert out_fail_resp.json()["error_code"] == "MODEL_OUTPUT_INVALID"
        monkeypatch.undo()
        out_replay = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_out_fail},
            json=out_fail_payload,
        )
        assert out_replay.status_code == 500
        assert out_replay.json()["error_code"] == "MODEL_OUTPUT_INVALID"

        # 4. MODEL_TIMEOUT (503, retryable=True): discards late prediction, retries against original snapshot + new deployment!
        class SlowModel:
            def predict(self, features: ModelInput) -> ModelOutput:
                time.sleep(0.08)
                return ModelOutput(risk_label="low_risk")

        async def _pinned_slow(conn: object, cache: object, **kwargs: object) -> object:
            from src.api.deployments import PinnedDeployment

            active = await _get_current_active(conn)
            return PinnedDeployment(
                deployment_internal_id=active[0],
                deployment_uuid=active[1],
                version_uuid=active[2],
                model=SlowModel(),
            )

        monkeypatch.setattr("src.api.scoring_submissions.resolve_active_deployment", _pinned_slow)
        k_timeout = str(uuid7())
        timeout_payload = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-TIMEOUT",
            "company_id": company_id,
            "requested_amount": "250000.00",
            "currency": "EUR",
        }
        timeout_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_timeout},
            json=timeout_payload,
        )
        assert timeout_resp.status_code == 503
        assert timeout_resp.json()["error_code"] == "MODEL_TIMEOUT"
        assert timeout_resp.json()["retryable"] is True
        monkeypatch.undo()

        # Before retrying: append a higher-revenue snapshot AND deploy a stricter model (15% ceiling).
        # Original pos_snap had revenue=1,000,000 and requested=250,000 (25% > 15% and 20% -> high_risk).
        # The newer snapshot has revenue=5,000,000 (would be low_risk if wrongly used!).
        await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2026-01-01T00:00:00Z",
                "employees": 20,
                "annual_revenue": "5000000.00",
                "currency": "EUR",
            },
        )
        active = (await client.get("/api/v1/scoring/model-deployments/active")).json()
        v2 = (
            await client.post(
                "/api/v1/scoring/model-versions",
                json={
                    "model_id": active["model_id"],
                    "implementation": "heuristic_v1",
                    "training_dataset_version": "0.0.2",
                    "params": {
                        "revenue_per_employee_floor": "45000",
                        "requested_to_revenue_ceiling": "0.15",
                    },
                },
            )
        ).json()
        await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": v2["version_id"],
                "expected_active_deployment_id": active["deployment_id"],
            },
        )

        # Retry after timeout -> 200 OK using ORIGINAL pos_snap (high_risk) and NEW active deployment (v2)!
        recovered = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_timeout},
            json=timeout_payload,
        )
        assert recovered.status_code == 200
        rec_body = recovered.json()
        assert rec_body["model_version"] == v2["version_id"]
        assert rec_body["risk_label"] == "high_risk"

        # Verify both attempts (timeout + success) exist on that submission and success takes precedence over a later error.
        async with app.state.db_engine.begin() as conn:
            t_sub = (
                await conn.execute(
                    sa.select(ScoringSubmission.id, ScoringSubmission.company_details_id).where(
                        ScoringSubmission.idempotency_key == UUID(k_timeout)
                    )
                )
            ).one()
            pos_snap_pk = await conn.scalar(
                sa.select(CompanyDetails.id).where(CompanyDetails.uuid == UUID(pos_snap))
            )
            assert t_sub.company_details_id == pos_snap_pk
            dep_pk = await conn.scalar(
                sa.select(ModelDeployment.id).order_by(ModelDeployment.id.desc()).limit(1)
            )
            # Insert a later error row after the live success to verify success still wins on replay.
            await conn.execute(
                sa.insert(ScoringResult).values(
                    scoring_submission_id=t_sub.id,
                    model_deployment_id=dep_pk,
                    execution_mode="live",
                    status="error",
                    error_code="MODEL_TIMEOUT",
                    error_message="Late error",
                    latency_ms=1,
                )
            )

        replay_after_late_error = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_timeout},
            json=timeout_payload,
        )
        assert replay_after_late_error.status_code == 200
        assert replay_after_late_error.json() == rec_body

        # 5. Crash between commits: submission committed with 0 scoring_results, recovered after snapshot & deployment changes.
        k_crash = str(uuid7())
        crash_payload = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-CRASH",
            "company_id": company_id,
            "requested_amount": "50000.00",
            "currency": "EUR",
        }
        from src.api.scoring_submissions import (
            CreateScoringSubmissionRequest,
            compute_request_hash,
        )

        parsed_crash = CreateScoringSubmissionRequest.model_validate(crash_payload)
        async with app.state.db_engine.begin() as conn:
            zero_snap_pk = await conn.scalar(
                sa.select(CompanyDetails.id).where(CompanyDetails.uuid == UUID(zero_snap))
            )
            # Pin zero_snap in the crashed submission even though newer positive snapshots already exist!
            await conn.execute(
                sa.insert(ScoringSubmission).values(
                    external_application_id=parsed_crash.external_application_id,
                    company_details_id=zero_snap_pk,
                    idempotency_key=UUID(k_crash),
                    request_hash=compute_request_hash(parsed_crash),
                    requested_amount=parsed_crash.requested_amount,
                    currency=parsed_crash.currency,
                    fast_review_required=False,
                    referred_by_partner_channel=False,
                    source_system=parsed_crash.source_system,
                )
            )

        # Retry recovers the crashed submission against its ORIGINAL pinned snapshot (zero_snap -> MODEL_INPUT_INVALID 422),
        # proving it did NOT re-resolve to the newer positive snapshots!
        crash_retry_invalid = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_crash},
            json=crash_payload,
        )
        assert crash_retry_invalid.status_code == 422
        assert crash_retry_invalid.json()["error_code"] == "MODEL_INPUT_INVALID"

        # Also verify crash recovery succeeding with 200 when pinned to pos_snap (despite newer 5M snapshot) + new deployment.
        k_crash_ok = str(uuid7())
        crash_ok_payload = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-CRASH-OK",
            "company_id": company_id,
            "requested_amount": "250000.00",
            "currency": "EUR",
        }
        parsed_crash_ok = CreateScoringSubmissionRequest.model_validate(crash_ok_payload)
        async with app.state.db_engine.begin() as conn:
            pos_snap_pk = await conn.scalar(
                sa.select(CompanyDetails.id).where(CompanyDetails.uuid == UUID(pos_snap))
            )
            await conn.execute(
                sa.insert(ScoringSubmission).values(
                    external_application_id=parsed_crash_ok.external_application_id,
                    company_details_id=pos_snap_pk,
                    idempotency_key=UUID(k_crash_ok),
                    request_hash=compute_request_hash(parsed_crash_ok),
                    requested_amount=parsed_crash_ok.requested_amount,
                    currency=parsed_crash_ok.currency,
                    fast_review_required=False,
                    referred_by_partner_channel=False,
                    source_system=parsed_crash_ok.source_system,
                )
            )

        crash_ok_retry = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": k_crash_ok},
            json=crash_ok_payload,
        )
        assert crash_ok_retry.status_code == 200
        assert crash_ok_retry.json()["risk_label"] == "high_risk"
        assert crash_ok_retry.json()["model_version"] == v2["version_id"]


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_concurrent_races_across_independent_connections(
    isolated_postgres_database: sa.URL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify real multi-connection PostgreSQL races: advisory lock, 23505 conflicts, uq_live_success, and mixed success/failure."""
    from src.api.deployments import PinnedDeployment, resolve_active_deployment
    from src.api.scoring_submissions import _application_lock_key
    from src.scoring.contracts import ModelInput, ModelOutput

    settings = _isolated_settings(isolated_postgres_database, model_timeout=0.08)
    replica_a = create_app(settings)
    replica_b = create_app(settings)

    async with (
        replica_a.router.lifespan_context(replica_a),
        replica_b.router.lifespan_context(replica_b),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=replica_a),
            base_url="http://replica-a",
        ) as client_a,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=replica_b),
            base_url="http://replica-b",
        ) as client_b,
    ):
        company_a = (
            await client_a.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B88004411",
                    "name": "Race Alpha SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            )
        ).json()["company_id"]
        company_b = (
            await client_a.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B88004422",
                    "name": "Race Beta SL",
                    "ine_community_code": "09",
                    "nace_code": "C",
                },
            )
        ).json()["company_id"]

        for cid in (company_a, company_b):
            await client_a.post(
                f"/api/v1/business/companies/{cid}/details",
                json={
                    "effective_at": "2025-01-01T00:00:00Z",
                    "employees": 25,
                    "annual_revenue": "1500000.00",
                    "currency": "EUR",
                },
            )

        # 1. Simultaneous first submissions with DIFFERENT keys for same (source_system, external_application_id)
        #    and DIFFERENT companies: advisory lock serializes them -> one 201, one 409 APPLICATION_COMPANY_CONFLICT.
        lock_key = _application_lock_key("legacy_crm", "APP-SIMULTANEOUS-1")
        async with replica_a.state.db_engine.begin() as holder:
            holder_pid = await holder.scalar(sa.select(sa.func.pg_backend_pid()))
            await holder.execute(
                sa.select(
                    sa.func.pg_advisory_xact_lock(
                        sa.func.hashtextextended(lock_key, sa.cast(0, sa.dialects.postgresql.BIGINT))
                    )
                )
            )

            task_a = asyncio.create_task(
                client_a.post(
                    "/api/v1/business/scoring-submissions",
                    headers={"Idempotency-Key": str(uuid7())},
                    json={
                        "source_system": "legacy_crm",
                        "external_application_id": "APP-SIMULTANEOUS-1",
                        "company_id": company_a,
                        "requested_amount": "50000.00",
                        "currency": "EUR",
                    },
                )
            )
            task_b = asyncio.create_task(
                client_b.post(
                    "/api/v1/business/scoring-submissions",
                    headers={"Idempotency-Key": str(uuid7())},
                    json={
                        "source_system": "legacy_crm",
                        "external_application_id": "APP-SIMULTANEOUS-1",
                        "company_id": company_b,
                        "requested_amount": "50000.00",
                        "currency": "EUR",
                    },
                )
            )

            pg_stat = sa.table("pg_stat_activity", sa.column("pid"))
            blocking_query = sa.select(sa.func.count()).select_from(pg_stat).where(
                sa.literal(holder_pid) == sa.any_(sa.func.pg_blocking_pids(pg_stat.c.pid))
            )
            async with replica_b.state.db_engine.connect() as observer:
                for _ in range(100):
                    blocked_count = await observer.scalar(blocking_query)
                    if blocked_count == 2:
                        break
                    await asyncio.sleep(0.02)
                else:
                    pytest.fail("Both simultaneous first submissions did not block on advisory lock")

        resp_a, resp_b = await asyncio.gather(task_a, task_b)
        assert sorted([resp_a.status_code, resp_b.status_code]) == [201, 409]
        loser = resp_b if resp_a.status_code == 201 else resp_a
        assert loser.json()["error_code"] == "APPLICATION_COMPANY_CONFLICT"

        # 2. Same-key concurrent race with DIFFERENT payloads (different external_application_id -> different advisory locks)
        #    Both pass initial check, hit real PostgreSQL 23505 on (source_system, idempotency_key), loser rolls back -> 409 IDEMPOTENCY_CONFLICT.
        from src.api import company_details as company_details_mod

        orig_resolve_cd = company_details_mod.resolve_company_details
        cd_barrier = asyncio.Barrier(2)

        async def _barrier_resolve_cd(*args: object, **kwargs: object) -> object:
            await cd_barrier.wait()
            return await orig_resolve_cd(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr("src.api.scoring_submissions.resolve_company_details", _barrier_resolve_cd)
        shared_conflict_key = str(uuid7())
        diff_a, diff_b = await asyncio.gather(
            client_a.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": shared_conflict_key},
                json={
                    "source_system": "legacy_crm",
                    "external_application_id": "APP-KEY-RACE-A",
                    "company_id": company_a,
                    "requested_amount": "50000.00",
                    "currency": "EUR",
                },
            ),
            client_b.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": shared_conflict_key},
                json={
                    "source_system": "legacy_crm",
                    "external_application_id": "APP-KEY-RACE-B",
                    "company_id": company_a,
                    "requested_amount": "60000.00",
                    "currency": "EUR",
                },
            ),
        )
        monkeypatch.undo()
        assert sorted([diff_a.status_code, diff_b.status_code]) == [201, 409]
        diff_loser = diff_b if diff_a.status_code == 201 else diff_a
        assert diff_loser.json()["error_code"] == "IDEMPOTENCY_CONFLICT"

        # 3. Same-key concurrent optimistic scoring race: both replicas enter Step 2 and compute before either commits!
        #    One commits uq_live_success; the other hits 23505, rolls back, reads winner, returns 200 with exact same result!
        same_key = str(uuid7())
        same_payload = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-OPTIMISTIC-RACE",
            "company_id": company_a,
            "requested_amount": "50000.00",
            "currency": "EUR",
        }
        # Pre-commit submission via crash-like insert or let replica_a create it and synchronize Step 2 on both replicas:
        from src.api.scoring_submissions import (
            CreateScoringSubmissionRequest,
            compute_request_hash,
        )

        parsed_same = CreateScoringSubmissionRequest.model_validate(same_payload)
        async with replica_a.state.db_engine.begin() as conn:
            snap_pk = await conn.scalar(
                sa.select(CompanyDetails.id)
                .join(Company, CompanyDetails.company_id == Company.id)
                .where(Company.uuid == UUID(company_a))
                .limit(1)
            )
            race_sub_pk = (
                await conn.execute(
                    sa.insert(ScoringSubmission)
                    .values(
                        external_application_id=parsed_same.external_application_id,
                        company_details_id=snap_pk,
                        idempotency_key=UUID(same_key),
                        request_hash=compute_request_hash(parsed_same),
                        requested_amount=parsed_same.requested_amount,
                        currency=parsed_same.currency,
                        fast_review_required=False,
                        referred_by_partner_channel=False,
                        source_system=parsed_same.source_system,
                    )
                    .returning(ScoringSubmission.id)
                )
            ).scalar_one()

        step2_barrier = asyncio.Barrier(2)

        async def _barrier_resolve_dep(conn: object, cache: object, **kwargs: object) -> PinnedDeployment:
            pinned = await resolve_active_deployment(conn, cache, **kwargs)  # type: ignore[arg-type]
            await step2_barrier.wait()
            return pinned

        monkeypatch.setattr("src.api.scoring_submissions.resolve_active_deployment", _barrier_resolve_dep)
        opt_a, opt_b = await asyncio.gather(
            client_a.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": same_key},
                json=same_payload,
            ),
            client_b.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": same_key},
                json=same_payload,
            ),
        )
        monkeypatch.undo()
        assert opt_a.status_code == 200
        assert opt_b.status_code == 200
        assert opt_a.json() == opt_b.json()

        async with replica_a.state.db_engine.connect() as conn:
            race_results = (
                await conn.execute(
                    sa.select(ScoringResult.uuid, ScoringResult.status).where(
                        ScoringResult.scoring_submission_id == race_sub_pk
                    )
                )
            ).all()
            assert len(race_results) == 1
            assert race_results[0].status == "success"

        # 4. Also test fresh 201 + concurrent 200 when creator wins vs loses uq_live_success, AND mixed success + failure race!
        mixed_key = str(uuid7())
        mixed_payload = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-MIXED-RACE",
            "company_id": company_a,
            "requested_amount": "50000.00",
            "currency": "EUR",
        }
        parsed_mixed = CreateScoringSubmissionRequest.model_validate(mixed_payload)
        async with replica_a.state.db_engine.begin() as conn:
            mixed_sub_pk = (
                await conn.execute(
                    sa.insert(ScoringSubmission)
                    .values(
                        external_application_id=parsed_mixed.external_application_id,
                        company_details_id=snap_pk,
                        idempotency_key=UUID(mixed_key),
                        request_hash=compute_request_hash(parsed_mixed),
                        requested_amount=parsed_mixed.requested_amount,
                        currency=parsed_mixed.currency,
                        fast_review_required=False,
                        referred_by_partner_channel=False,
                        source_system=parsed_mixed.source_system,
                    )
                    .returning(ScoringSubmission.id)
                )
            ).scalar_one()

        class FailingModel:
            def predict(self, features: ModelInput) -> ModelOutput:
                raise RuntimeError("transient race error")

        mixed_barrier = asyncio.Barrier(2)
        winner_committed = asyncio.Event()
        call_counter = 0

        async def _mixed_resolve_dep(conn: object, cache: object, **kwargs: object) -> PinnedDeployment:
            nonlocal call_counter
            call_counter += 1
            idx = call_counter
            real_pinned = await resolve_active_deployment(conn, cache, **kwargs)  # type: ignore[arg-type]
            await mixed_barrier.wait()
            if idx == 1:
                return real_pinned
            # Second contender waits until the first contender commits its live success, then fails!
            await winner_committed.wait()
            return PinnedDeployment(
                deployment_internal_id=real_pinned.deployment_internal_id,
                deployment_uuid=real_pinned.deployment_uuid,
                version_uuid=real_pinned.version_uuid,
                model=FailingModel(),
            )

        from src.api import scoring_submissions as ss_mod

        orig_persist_success = ss_mod._persist_live_success

        async def _signal_persist_success(*args: object, **kwargs: object) -> tuple[object, bool]:
            res = await orig_persist_success(*args, **kwargs)  # type: ignore[arg-type]
            winner_committed.set()
            return res

        monkeypatch.setattr("src.api.scoring_submissions.resolve_active_deployment", _mixed_resolve_dep)
        monkeypatch.setattr("src.api.scoring_submissions._persist_live_success", _signal_persist_success)

        mix_a, mix_b = await asyncio.gather(
            client_a.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": mixed_key},
                json=mixed_payload,
            ),
            client_b.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": mixed_key},
                json=mixed_payload,
            ),
        )
        monkeypatch.undo()

        # Both return 200 with the committed live success (the failing contender persisted its error, saw winner, returned winner!).
        assert mix_a.status_code == 200
        assert mix_b.status_code == 200
        assert mix_a.json() == mix_b.json()

        async with replica_a.state.db_engine.connect() as conn:
            mixed_rows = (
                await conn.execute(
                    sa.select(ScoringResult.status, ScoringResult.error_code)
                    .where(ScoringResult.scoring_submission_id == mixed_sub_pk)
                    .order_by(ScoringResult.id.asc())
                )
            ).all()
            assert [(r.status, r.error_code) for r in mixed_rows] == [
                ("success", None),
                ("error", "MODEL_EXECUTION_FAILED"),
            ]

        # Subsequent retry still prefers the committed live success over the later error row.
        after_mixed = await client_a.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": mixed_key},
            json=mixed_payload,
        )
        assert after_mixed.status_code == 200
        assert after_mixed.json() == mix_a.json()

        # 5. Fresh same-key identical-payload race from scratch:
        #    One creates submission (created_here=True), both compute concurrently in Step 2.
        #    If the creator wins uq_live_success -> [200, 201]; if the non-creator wins -> [200, 200].
        fresh_same_key = str(uuid7())
        fresh_same_payload = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-FRESH-SAME-KEY",
            "company_id": company_a,
            "requested_amount": "50000.00",
            "currency": "EUR",
        }
        fresh_barrier = asyncio.Barrier(2)

        async def _fresh_barrier_dep(conn: object, cache: object, **kwargs: object) -> PinnedDeployment:
            pinned = await resolve_active_deployment(conn, cache, **kwargs)  # type: ignore[arg-type]
            await fresh_barrier.wait()
            return pinned

        monkeypatch.setattr("src.api.scoring_submissions.resolve_active_deployment", _fresh_barrier_dep)
        fresh_a, fresh_b = await asyncio.gather(
            client_a.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": fresh_same_key},
                json=fresh_same_payload,
            ),
            client_b.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": fresh_same_key},
                json=fresh_same_payload,
            ),
        )
        monkeypatch.undo()
        assert sorted([fresh_a.status_code, fresh_b.status_code]) in ([200, 201], [200, 200])
        assert fresh_a.json() == fresh_b.json()


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_live_scoring_caps_multi_transaction_work_to_overall_http_deadline(
    isolated_postgres_database: sa.URL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cap multi-transaction live scoring to one overall http_timeout budget."""
    import time

    from src.api import company_details as company_details_mod
    from src.api.deployments import resolve_active_deployment

    setup_app = create_app(_isolated_settings(isolated_postgres_database))
    async with (
        setup_app.router.lifespan_context(setup_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=setup_app),
            base_url="http://testserver",
        ) as setup_client,
    ):
        company = (
            await setup_client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B88009911",
                    "name": "Deadline Cap SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            )
        ).json()
        await setup_client.post(
            f"/api/v1/business/companies/{company['company_id']}/details",
            json={
                "effective_at": "2025-01-01T00:00:00Z",
                "employees": 20,
                "annual_revenue": "1000000.00",
                "currency": "EUR",
            },
        )

    tight_app = create_app(
        _isolated_settings(isolated_postgres_database, http_timeout=0.16)
    )
    orig_resolve_cd = company_details_mod.resolve_company_details

    async def _slow_tx1_resolve_cd(
        conn: object, *args: object, **kwargs: object
    ) -> object:
        await conn.execute(sa.select(sa.func.pg_sleep(0.09)))  # type: ignore[attr-defined]
        return await orig_resolve_cd(conn, *args, **kwargs)  # type: ignore[arg-type]

    async def _slow_tx2_resolve_dep(
        conn: object, cache: object, **kwargs: object
    ) -> object:
        await conn.execute(sa.select(sa.func.pg_sleep(0.10)))  # type: ignore[attr-defined]
        return await resolve_active_deployment(conn, cache, **kwargs)  # type: ignore[arg-type]

    async with (
        tight_app.router.lifespan_context(tight_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=tight_app),
            base_url="http://testserver",
        ) as client,
    ):
        monkeypatch.setattr(
            "src.api.scoring_submissions.resolve_company_details",
            _slow_tx1_resolve_cd,
        )
        monkeypatch.setattr(
            "src.api.scoring_submissions.resolve_active_deployment",
            _slow_tx2_resolve_dep,
        )
        started = time.monotonic()
        resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-DEADLINE-CAP",
                "company_id": company["company_id"],
                "requested_amount": "50000.00",
                "currency": "EUR",
            },
        )
        elapsed = time.monotonic() - started

    assert resp.status_code == 503
    assert resp.json()["error_code"] == "DATABASE_UNAVAILABLE"
    assert elapsed < 0.25
