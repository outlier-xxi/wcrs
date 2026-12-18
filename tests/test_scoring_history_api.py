"""Tests for Business API and Scoring API scoring history reads."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4, uuid7

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.app import create_app
from src.common.settings import Settings
from src.db.models import ModelDeployment, ScoringResult, ScoringSubmission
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
        db_password=SecretStr(url.password),
        **overrides,
    )


def _unavailable_db_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Build settings pointing at an unreachable database port."""
    monkeypatch.setenv("DB_PASSWORD", "super-secret-password")
    return Settings(_env_file=None, db_port=1, db_pool_timeout=0.05)


@pytest.mark.anyio
async def test_business_scoring_submissions_read_validation_and_db_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Require source_system, validate filters/cursors/limits, and map DB outages."""
    app = create_app(_unavailable_db_settings(monkeypatch))
    sub_id = uuid7()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Missing source_system on list & detail -> 422 VALIDATION_ERROR.
        for path in (
            "/api/v1/business/scoring-submissions",
            f"/api/v1/business/scoring-submissions/{sub_id}",
        ):
            missing_src = await client.get(path)
            assert missing_src.status_code == 422
            assert missing_src.json()["error_code"] == "VALIDATION_ERROR"
            assert missing_src.json()["details"][0]["field"] == "source_system"
            assert missing_src.json()["details"][0]["code"] == "FIELD_REQUIRED"

        # Invalid source_system -> 422 VALIDATION_ERROR.
        bad_src = await client.get(
            "/api/v1/business/scoring-submissions?source_system=unknown"
        )
        assert bad_src.status_code == 422
        assert bad_src.json()["error_code"] == "VALIDATION_ERROR"
        assert bad_src.json()["details"][0]["field"] == "source_system"
        assert bad_src.json()["details"][0]["code"] == "INVALID_CHOICE"

        # Invalid range, naive datetime, bad cursor, limit bounds, bad UUIDs -> 422.
        invalid_queries = [
            "/api/v1/business/scoring-submissions?source_system=legacy_crm&created_from=2026-01-02T00:00:00Z&created_to=2026-01-01T00:00:00Z",
            "/api/v1/business/scoring-submissions?source_system=legacy_crm&created_from=2026-01-01T00:00:00",
            "/api/v1/business/scoring-submissions?source_system=legacy_crm&cursor=bad-cursor",
            "/api/v1/business/scoring-submissions?source_system=legacy_crm&limit=0",
            "/api/v1/business/scoring-submissions?source_system=legacy_crm&limit=201",
            "/api/v1/business/scoring-submissions?source_system=legacy_crm&company_id=not-a-uuid",
            "/api/v1/business/scoring-submissions?source_system=legacy_crm&external_application_id=   ",
            "/api/v1/business/scoring-submissions/not-a-uuid?source_system=legacy_crm",
        ]
        for url in invalid_queries:
            resp = await client.get(url)
            assert resp.status_code == 422, f"Expected 422 for {url}, got {resp.status_code}"
            assert resp.json()["error_code"] == "VALIDATION_ERROR"

        # Unavailable DB -> 503 DATABASE_UNAVAILABLE without leaking secrets.
        for url in (
            "/api/v1/business/scoring-submissions?source_system=legacy_crm",
            f"/api/v1/business/scoring-submissions/{sub_id}?source_system=legacy_crm",
        ):
            down = await client.get(url)
            assert down.status_code == 503
            assert down.json()["error_code"] == "DATABASE_UNAVAILABLE"
            assert "super-secret-password" not in down.text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_business_scoring_submissions_list_detail_isolation_and_tied_pagination(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: PostgresTestSettings,
) -> None:
    """List/detail submissions with filters, source isolation, tied-timestamp pagination, and no internal IDs."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Empty page returns {"items": [], "next_cursor": None}.
        empty = await client.get(
            "/api/v1/business/scoring-submissions?source_system=legacy_crm"
        )
        assert empty.status_code == 200
        assert empty.json() == {"items": [], "next_cursor": None}

        # Create two companies with snapshots.
        c1 = (
            await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B11112222",
                    "name": "Alpha SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            )
        ).json()["company_id"]
        c2 = (
            await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B33334444",
                    "name": "Beta SL",
                    "ine_community_code": "09",
                    "nace_code": "C",
                },
            )
        ).json()["company_id"]

        snap1 = (
            await client.post(
                f"/api/v1/business/companies/{c1}/details",
                json={
                    "effective_at": "2025-01-01T00:00:00Z",
                    "employees": 25,
                    "annual_revenue": "1500000.00",
                    "currency": "EUR",
                },
            )
        ).json()["snapshot_id"]
        snap2 = (
            await client.post(
                f"/api/v1/business/companies/{c2}/details",
                json={
                    "effective_at": "2025-01-01T00:00:00Z",
                    "employees": 30,
                    "annual_revenue": "2000000.00",
                    "currency": "EUR",
                },
            )
        ).json()["snapshot_id"]

        # Create 4 legacy_crm submissions (with two sharing a tied created_at) and 1 manual_entry submission.
        t_old = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
        t_tie = datetime(2026, 6, 1, 11, 0, 0, tzinfo=UTC)
        t_new = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

        async def _submit(
            *,
            source_system: str,
            ext_id: str,
            company_id: str,
            amount: str,
            fast_review: bool = False,
            partner: bool = False,
        ) -> dict[str, object]:
            key = str(uuid7())
            resp = await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": key},
                json={
                    "source_system": source_system,
                    "external_application_id": ext_id,
                    "company_id": company_id,
                    "requested_amount": amount,
                    "currency": "EUR",
                    "fast_review_required": fast_review,
                    "referred_by_partner_channel": partner,
                },
            )
            assert resp.status_code == 201
            return {**resp.json(), "idempotency_key": key}

        s1 = await _submit(
            source_system="legacy_crm",
            ext_id="APP-1",
            company_id=c1,
            amount="100000.00",
            fast_review=True,
        )
        s2 = await _submit(
            source_system="legacy_crm",
            ext_id="APP-2",
            company_id=c1,
            amount="150000.00",
        )
        s3 = await _submit(
            source_system="legacy_crm",
            ext_id="APP-2",
            company_id=c1,
            amount="175000.00",
            partner=True,
        )
        s4 = await _submit(
            source_system="legacy_crm",
            ext_id="APP-3",
            company_id=c2,
            amount="200000.00",
        )
        s_other = await _submit(
            source_system="manual_entry",
            ext_id="APP-1",
            company_id=c1,
            amount="50000.00",
        )

        # Pin deterministic created_at timestamps including an exact tie on s2 and s3.
        migrator_url = isolated_postgres_database.set(
            username="wcrs_migrator",
            password=postgres_test_settings.migrator_password.get_secret_value(),
        )
        migrator_engine = create_async_engine(migrator_url)
        try:
            async with migrator_engine.begin() as conn:
                for sub_id, ts in (
                    (s1["submission_id"], t_old),
                    (s2["submission_id"], t_tie),
                    (s3["submission_id"], t_tie),
                    (s4["submission_id"], t_new),
                    (s_other["submission_id"], t_new + timedelta(minutes=5)),
                ):
                    await conn.execute(
                        sa.update(ScoringSubmission)
                        .where(ScoringSubmission.uuid == sa.cast(sub_id, sa.Uuid))
                        .values(created_at=ts)
                    )
        finally:
            await migrator_engine.dispose()

        # Verify multi-page cursor pagination across tied timestamps (s4, s3, s2, s1) and terminal page.
        page1 = await client.get(
            "/api/v1/business/scoring-submissions?source_system=legacy_crm&limit=2"
        )
        assert page1.status_code == 200
        p1 = page1.json()
        assert [item["submission_id"] for item in p1["items"]] == [
            s4["submission_id"],
            s3["submission_id"],
        ]
        assert p1["next_cursor"] is not None

        # Cross-source cursor replay must fail with 422 INVALID_CURSOR.
        bad_scope_cursor = await client.get(
            f"/api/v1/business/scoring-submissions?source_system=manual_entry&cursor={p1['next_cursor']}"
        )
        assert bad_scope_cursor.status_code == 422
        assert bad_scope_cursor.json()["error_code"] == "VALIDATION_ERROR"
        assert bad_scope_cursor.json()["details"][0]["code"] == "INVALID_CURSOR"

        # Page 2 with same source_system resumes cleanly at tied s2, then s1, and returns terminal next_cursor=None.
        page2 = await client.get(
            f"/api/v1/business/scoring-submissions?source_system=legacy_crm&limit=2&cursor={p1['next_cursor']}"
        )
        assert page2.status_code == 200
        p2 = page2.json()
        assert [item["submission_id"] for item in p2["items"]] == [
            s2["submission_id"],
            s1["submission_id"],
        ]
        assert p2["next_cursor"] is None

        # Verify exact public shape and absence of internal BIGINT IDs / request_hash.
        expected_s1 = {
            "submission_id": s1["submission_id"],
            "company_id": c1,
            "company_details_id": snap1,
            "idempotency_key": s1["idempotency_key"],
            "external_application_id": "APP-1",
            "source_system": "legacy_crm",
            "requested_amount": "100000.00",
            "currency": "EUR",
            "fast_review_required": True,
            "referred_by_partner_channel": False,
            "created_at": p2["items"][1]["created_at"],
        }
        assert p2["items"][1] == expected_s1
        assert set(p2["items"][1].keys()) == set(expected_s1.keys())

        # Filters: external_application_id, company_id, created_from/created_to.
        by_ext = await client.get(
            "/api/v1/business/scoring-submissions?source_system=legacy_crm&external_application_id=%20APP-2%20"
        )
        assert by_ext.status_code == 200
        assert [i["submission_id"] for i in by_ext.json()["items"]] == [
            s3["submission_id"],
            s2["submission_id"],
        ]

        by_comp = await client.get(
            f"/api/v1/business/scoring-submissions?source_system=legacy_crm&company_id={c2}"
        )
        assert by_comp.status_code == 200
        assert [i["submission_id"] for i in by_comp.json()["items"]] == [
            s4["submission_id"]
        ]
        assert by_comp.json()["items"][0]["company_details_id"] == snap2

        by_dates = await client.get(
            "/api/v1/business/scoring-submissions?source_system=legacy_crm"
            "&created_from=2026-06-01T10:30:00Z&created_to=2026-06-01T11:30:00Z"
        )
        assert by_dates.status_code == 200
        assert [i["submission_id"] for i in by_dates.json()["items"]] == [
            s3["submission_id"],
            s2["submission_id"],
        ]

        # Detail endpoint returns submission for matching source_system and 404 for cross-source or unknown UUID.
        detail_ok = await client.get(
            f"/api/v1/business/scoring-submissions/{s1['submission_id']}?source_system=legacy_crm"
        )
        assert detail_ok.status_code == 200
        assert detail_ok.json() == expected_s1

        cross_source = await client.get(
            f"/api/v1/business/scoring-submissions/{s1['submission_id']}?source_system=manual_entry"
        )
        assert cross_source.status_code == 404
        assert cross_source.json()["error_code"] == "SUBMISSION_NOT_FOUND"

        unknown = await client.get(
            f"/api/v1/business/scoring-submissions/{uuid4()}?source_system=legacy_crm"
        )
        assert unknown.status_code == 404
        assert unknown.json()["error_code"] == "SUBMISSION_NOT_FOUND"


@pytest.mark.anyio
async def test_business_scoring_results_read_validation_and_db_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Require source_system and validate filters/cursors/limits on Business scoring results."""
    app = create_app(_unavailable_db_settings(monkeypatch))
    res_id = uuid7()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        for path in (
            "/api/v1/business/scoring-results",
            f"/api/v1/business/scoring-results/{res_id}",
        ):
            missing_src = await client.get(path)
            assert missing_src.status_code == 422
            assert missing_src.json()["error_code"] == "VALIDATION_ERROR"
            assert missing_src.json()["details"][0]["field"] == "source_system"
            assert missing_src.json()["details"][0]["code"] == "FIELD_REQUIRED"

        invalid_queries = [
            "/api/v1/business/scoring-results?source_system=unknown",
            "/api/v1/business/scoring-results?source_system=legacy_crm&status=pending",
            "/api/v1/business/scoring-results?source_system=legacy_crm&risk_label=medium",
            "/api/v1/business/scoring-results?source_system=legacy_crm&submission_id=bad-uuid",
            "/api/v1/business/scoring-results?source_system=legacy_crm&created_from=2026-01-02T00:00:00Z&created_to=2026-01-01T00:00:00Z",
            "/api/v1/business/scoring-results?source_system=legacy_crm&created_from=2026-01-01T00:00:00",
            "/api/v1/business/scoring-results?source_system=legacy_crm&cursor=bad",
            "/api/v1/business/scoring-results?source_system=legacy_crm&limit=0",
            "/api/v1/business/scoring-results?source_system=legacy_crm&limit=201",
            "/api/v1/business/scoring-results/not-a-uuid?source_system=legacy_crm",
        ]
        for url in invalid_queries:
            resp = await client.get(url)
            assert resp.status_code == 422, f"Expected 422 for {url}, got {resp.status_code}"
            assert resp.json()["error_code"] == "VALIDATION_ERROR"

        for url in (
            "/api/v1/business/scoring-results?source_system=legacy_crm",
            f"/api/v1/business/scoring-results/{res_id}?source_system=legacy_crm",
        ):
            down = await client.get(url)
            assert down.status_code == 503
            assert down.json()["error_code"] == "DATABASE_UNAVAILABLE"
            assert "super-secret-password" not in down.text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_business_scoring_results_list_detail_filters_errors_and_isolation(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: PostgresTestSettings,
) -> None:
    """List/detail Business scoring results with filters, safe error messages, tied pagination, and source isolation."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        empty = await client.get(
            "/api/v1/business/scoring-results?source_system=legacy_crm"
        )
        assert empty.status_code == 200
        assert empty.json() == {"items": [], "next_cursor": None}

        company_id = (
            await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B55556666",
                    "name": "Results SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            )
        ).json()["company_id"]
        await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-01-01T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
        )

        # Create one low_risk success, one high_risk success, and one manual_entry success.
        r_low = (
            await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": str(uuid7())},
                json={
                    "source_system": "legacy_crm",
                    "external_application_id": "APP-R1",
                    "company_id": company_id,
                    "requested_amount": "200000.00",
                    "currency": "EUR",
                },
            )
        ).json()
        r_high = (
            await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": str(uuid7())},
                json={
                    "source_system": "legacy_crm",
                    "external_application_id": "APP-R2",
                    "company_id": company_id,
                    "requested_amount": "400000.00",
                    "currency": "EUR",
                },
            )
        ).json()
        r_other = (
            await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": str(uuid7())},
                json={
                    "source_system": "manual_entry",
                    "external_application_id": "APP-R1",
                    "company_id": company_id,
                    "requested_amount": "100000.00",
                    "currency": "EUR",
                },
            )
        ).json()

        # Also create an error result via zero-revenue snapshot AND insert a raw diagnostic error_message in DB
        # to verify the API exposes ONLY the safe catalogue message.
        zero_snap = (
            await client.post(
                f"/api/v1/business/companies/{company_id}/details",
                json={
                    "effective_at": "2025-06-01T00:00:00Z",
                    "employees": 25,
                    "annual_revenue": "0.00",
                    "currency": "EUR",
                },
            )
        ).json()["snapshot_id"]
        err_resp = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-ERR",
                "company_id": company_id,
                "requested_amount": "10000.00",
                "currency": "EUR",
                "company_details_id": zero_snap,
            },
        )
        assert err_resp.status_code == 422
        assert err_resp.json()["error_code"] == "MODEL_INPUT_INVALID"

        # Add a shadow error result on APP-R1 with a raw diagnostic string in DB and pin tied timestamps.
        t_old = datetime(2026, 6, 2, 10, 0, 0, tzinfo=UTC)
        t_tie = datetime(2026, 6, 2, 11, 0, 0, tzinfo=UTC)
        t_new = datetime(2026, 6, 2, 12, 0, 0, tzinfo=UTC)

        migrator_url = isolated_postgres_database.set(
            username="wcrs_migrator",
            password=postgres_test_settings.migrator_password.get_secret_value(),
        )
        migrator_engine = create_async_engine(migrator_url)
        try:
            async with migrator_engine.begin() as conn:
                dep_id = await conn.scalar(sa.select(ModelDeployment.id).limit(1))
                dep_uuid = await conn.scalar(
                    sa.select(ModelDeployment.uuid).where(ModelDeployment.id == dep_id)
                )
                sub_r1_pk = await conn.scalar(
                    sa.select(ScoringSubmission.id).where(
                        ScoringSubmission.uuid == sa.cast(r_low["submission_id"], sa.Uuid)
                    )
                )
                err_res_uuid = await conn.scalar(
                    sa.select(ScoringResult.uuid)
                    .select_from(ScoringResult)
                    .join(
                        ScoringSubmission,
                        ScoringResult.scoring_submission_id == ScoringSubmission.id,
                    )
                    .where(ScoringSubmission.external_application_id == "APP-ERR")
                )
                shadow_err_uuid = (
                    await conn.execute(
                        sa.insert(ScoringResult)
                        .values(
                            scoring_submission_id=sub_r1_pk,
                            model_deployment_id=dep_id,
                            execution_mode="shadow",
                            status="error",
                            error_code="MODEL_EXECUTION_FAILED",
                            error_message="RAW_DB_EXCEPTION_DIAGNOSTIC_SECRET",
                            latency_ms=17,
                            created_at=t_new,
                        )
                        .returning(ScoringResult.uuid)
                    )
                ).scalar_one()

                # Pin timestamps: r_low (t_old), r_high (t_tie), err_res (t_tie), shadow_err (t_new).
                for res_uuid, ts in (
                    (r_low["result_id"], t_old),
                    (r_high["result_id"], t_tie),
                    (err_res_uuid, t_tie),
                    (shadow_err_uuid, t_new),
                    (r_other["result_id"], t_new + timedelta(minutes=1)),
                ):
                    await conn.execute(
                        sa.update(ScoringResult)
                        .where(ScoringResult.uuid == sa.cast(res_uuid, sa.Uuid))
                        .values(created_at=ts)
                    )
        finally:
            await migrator_engine.dispose()

        # Paginate legacy_crm results across tied timestamps (shadow_err, err_res, r_high, r_low).
        p1 = await client.get(
            "/api/v1/business/scoring-results?source_system=legacy_crm&limit=2"
        )
        assert p1.status_code == 200
        b1 = p1.json()
        assert [i["result_id"] for i in b1["items"]] == [
            str(shadow_err_uuid),
            str(err_res_uuid),
        ]
        assert b1["next_cursor"] is not None

        # Cross-source cursor must fail with 422 INVALID_CURSOR.
        bad_cursor = await client.get(
            f"/api/v1/business/scoring-results?source_system=manual_entry&cursor={b1['next_cursor']}"
        )
        assert bad_cursor.status_code == 422
        assert bad_cursor.json()["details"][0]["code"] == "INVALID_CURSOR"

        p2 = await client.get(
            f"/api/v1/business/scoring-results?source_system=legacy_crm&limit=2&cursor={b1['next_cursor']}"
        )
        assert p2.status_code == 200
        b2 = p2.json()
        assert [i["result_id"] for i in b2["items"]] == [
            r_high["result_id"],
            r_low["result_id"],
        ]
        assert b2["next_cursor"] is None

        # Verify safe catalogue error_message and public-only fields on shadow_err.
        shadow_item = b1["items"][0]
        assert "RAW_DB_EXCEPTION_DIAGNOSTIC_SECRET" not in p1.text
        assert shadow_item == {
            "result_id": str(shadow_err_uuid),
            "submission_id": r_low["submission_id"],
            "model_deployment_id": str(dep_uuid),
            "model_version": r_low["model_version"],
            "source_system": "legacy_crm",
            "execution_mode": "shadow",
            "status": "error",
            "risk_label": None,
            "risk_score": None,
            "error_code": "MODEL_EXECUTION_FAILED",
            "error_message": "The model could not complete the assessment.",
            "latency_ms": 17,
            "created_at": shadow_item["created_at"],
        }

        # Filters: submission_id, status, risk_label, date range.
        by_sub = await client.get(
            f"/api/v1/business/scoring-results?source_system=legacy_crm&submission_id={r_low['submission_id']}"
        )
        assert by_sub.status_code == 200
        assert [i["result_id"] for i in by_sub.json()["items"]] == [
            str(shadow_err_uuid),
            r_low["result_id"],
        ]

        by_status = await client.get(
            "/api/v1/business/scoring-results?source_system=legacy_crm&status=error"
        )
        assert by_status.status_code == 200
        assert [i["result_id"] for i in by_status.json()["items"]] == [
            str(shadow_err_uuid),
            str(err_res_uuid),
        ]

        by_label = await client.get(
            "/api/v1/business/scoring-results?source_system=legacy_crm&risk_label=high_risk"
        )
        assert by_label.status_code == 200
        assert [i["result_id"] for i in by_label.json()["items"]] == [r_high["result_id"]]

        by_date = await client.get(
            "/api/v1/business/scoring-results?source_system=legacy_crm"
            "&created_from=2026-06-02T10:30:00Z&created_to=2026-06-02T11:30:00Z"
        )
        assert by_date.status_code == 200
        assert [i["result_id"] for i in by_date.json()["items"]] == [
            str(err_res_uuid),
            r_high["result_id"],
        ]

        # Detail lookup + cross-source isolation + unknown UUID.
        detail_ok = await client.get(
            f"/api/v1/business/scoring-results/{shadow_err_uuid}?source_system=legacy_crm"
        )
        assert detail_ok.status_code == 200
        assert detail_ok.json() == shadow_item

        cross_source = await client.get(
            f"/api/v1/business/scoring-results/{r_low['result_id']}?source_system=manual_entry"
        )
        assert cross_source.status_code == 404
        assert cross_source.json()["error_code"] == "RESULT_NOT_FOUND"

        unknown = await client.get(
            f"/api/v1/business/scoring-results/{uuid4()}?source_system=legacy_crm"
        )
        assert unknown.status_code == 404
        assert unknown.json()["error_code"] == "RESULT_NOT_FOUND"


@pytest.mark.anyio
async def test_scoring_api_scoring_results_validation_and_db_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate optional filters, cursor/limit bounds, and 503 DB outage on Scoring API results."""
    app = create_app(_unavailable_db_settings(monkeypatch))
    res_id = uuid7()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        invalid_queries = [
            "/api/v1/scoring/scoring-results?source_system=unknown",
            "/api/v1/scoring/scoring-results?execution_mode=canary",
            "/api/v1/scoring/scoring-results?status=pending",
            "/api/v1/scoring/scoring-results?risk_label=medium",
            "/api/v1/scoring/scoring-results?submission_id=not-a-uuid",
            "/api/v1/scoring/scoring-results?created_from=2026-01-02T00:00:00Z&created_to=2026-01-01T00:00:00Z",
            "/api/v1/scoring/scoring-results?created_from=2026-01-01T00:00:00",
            "/api/v1/scoring/scoring-results?cursor=bad",
            "/api/v1/scoring/scoring-results?limit=0",
            "/api/v1/scoring/scoring-results?limit=201",
            "/api/v1/scoring/scoring-results/not-a-uuid",
        ]
        for url in invalid_queries:
            resp = await client.get(url)
            assert resp.status_code == 422, f"Expected 422 for {url}, got {resp.status_code}"
            assert resp.json()["error_code"] == "VALIDATION_ERROR"

        for url in (
            "/api/v1/scoring/scoring-results",
            f"/api/v1/scoring/scoring-results/{res_id}",
        ):
            down = await client.get(url)
            assert down.status_code == 503
            assert down.json()["error_code"] == "DATABASE_UNAVAILABLE"
            assert "super-secret-password" not in down.text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_scoring_api_scoring_results_troubleshooting_filters_and_pagination(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: PostgresTestSettings,
) -> None:
    """List/detail scoring results across sources and execution modes for troubleshooting."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        empty = await client.get("/api/v1/scoring/scoring-results")
        assert empty.status_code == 200
        assert empty.json() == {"items": [], "next_cursor": None}

        company_id = (
            await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B99990000",
                    "name": "Troubleshoot SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            )
        ).json()["company_id"]
        await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-01-01T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
        )

        r_legacy = (
            await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": str(uuid7())},
                json={
                    "source_system": "legacy_crm",
                    "external_application_id": "APP-T1",
                    "company_id": company_id,
                    "requested_amount": "200000.00",
                    "currency": "EUR",
                },
            )
        ).json()
        r_manual = (
            await client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": str(uuid7())},
                json={
                    "source_system": "manual_entry",
                    "external_application_id": "APP-T2",
                    "company_id": company_id,
                    "requested_amount": "400000.00",
                    "currency": "EUR",
                },
            )
        ).json()

        t_tie = datetime(2026, 6, 3, 12, 0, 0, tzinfo=UTC)
        t_latest = datetime(2026, 6, 3, 13, 0, 0, tzinfo=UTC)
        migrator_url = isolated_postgres_database.set(
            username="wcrs_migrator",
            password=postgres_test_settings.migrator_password.get_secret_value(),
        )
        migrator_engine = create_async_engine(migrator_url)
        try:
            async with migrator_engine.begin() as conn:
                dep_id = await conn.scalar(sa.select(ModelDeployment.id).limit(1))
                sub_manual_pk = await conn.scalar(
                    sa.select(ScoringSubmission.id).where(
                        ScoringSubmission.uuid == sa.cast(r_manual["submission_id"], sa.Uuid)
                    )
                )
                replay_err_uuid = (
                    await conn.execute(
                        sa.insert(ScoringResult)
                        .values(
                            scoring_submission_id=sub_manual_pk,
                            model_deployment_id=dep_id,
                            execution_mode="replay",
                            status="error",
                            error_code="MODEL_TIMEOUT",
                            error_message="RAW_TIMEOUT_INTERNAL_DIAGNOSTIC",
                            latency_ms=2001,
                            created_at=t_latest,
                        )
                        .returning(ScoringResult.uuid)
                    )
                ).scalar_one()
                for res_uuid, ts in (
                    (r_legacy["result_id"], t_tie),
                    (r_manual["result_id"], t_tie),
                    (replay_err_uuid, t_latest),
                ):
                    await conn.execute(
                        sa.update(ScoringResult)
                        .where(ScoringResult.uuid == sa.cast(res_uuid, sa.Uuid))
                        .values(created_at=ts)
                    )
        finally:
            await migrator_engine.dispose()

        # Cross-source pagination on tied timestamps.
        p1 = await client.get("/api/v1/scoring/scoring-results?limit=2")
        assert p1.status_code == 200
        b1 = p1.json()
        assert [i["result_id"] for i in b1["items"]] == [
            str(replay_err_uuid),
            r_manual["result_id"],
        ]
        assert b1["next_cursor"] is not None
        assert "RAW_TIMEOUT_INTERNAL_DIAGNOSTIC" not in p1.text
        assert b1["items"][0]["error_message"] == "Scoring exceeded the execution time limit."

        p2 = await client.get(
            f"/api/v1/scoring/scoring-results?limit=2&cursor={b1['next_cursor']}"
        )
        assert p2.status_code == 200
        b2 = p2.json()
        assert [i["result_id"] for i in b2["items"]] == [r_legacy["result_id"]]
        assert b2["next_cursor"] is None

        # Business-scoped cursor must be rejected by Scoring API.
        biz_page = await client.get(
            "/api/v1/business/scoring-results?source_system=manual_entry&limit=1"
        )
        biz_cursor = biz_page.json()["next_cursor"]
        assert biz_cursor is not None
        cross_api_cursor = await client.get(
            f"/api/v1/scoring/scoring-results?cursor={biz_cursor}"
        )
        assert cross_api_cursor.status_code == 422
        assert cross_api_cursor.json()["details"][0]["code"] == "INVALID_CURSOR"

        # Filters: source_system, execution_mode, submission_id, status, risk_label, date range.
        assert [
            i["result_id"]
            for i in (
                await client.get(
                    "/api/v1/scoring/scoring-results?source_system=legacy_crm"
                )
            ).json()["items"]
        ] == [r_legacy["result_id"]]

        assert [
            i["result_id"]
            for i in (
                await client.get(
                    "/api/v1/scoring/scoring-results?execution_mode=replay"
                )
            ).json()["items"]
        ] == [str(replay_err_uuid)]

        assert [
            i["result_id"]
            for i in (
                await client.get(
                    f"/api/v1/scoring/scoring-results?submission_id={r_manual['submission_id']}&status=error"
                )
            ).json()["items"]
        ] == [str(replay_err_uuid)]

        assert [
            i["result_id"]
            for i in (
                await client.get(
                    "/api/v1/scoring/scoring-results?risk_label=high_risk"
                )
            ).json()["items"]
        ] == [r_manual["result_id"]]

        assert [
            i["result_id"]
            for i in (
                await client.get(
                    "/api/v1/scoring/scoring-results"
                    "?created_from=2026-06-03T12:30:00Z&created_to=2026-06-03T13:30:00Z"
                )
            ).json()["items"]
        ] == [str(replay_err_uuid)]

        # Detail lookup works for any source_system and returns 404 RESULT_NOT_FOUND for unknown UUID.
        detail_ok = await client.get(
            f"/api/v1/scoring/scoring-results/{r_legacy['result_id']}"
        )
        assert detail_ok.status_code == 200
        assert detail_ok.json()["source_system"] == "legacy_crm"

        unknown = await client.get(f"/api/v1/scoring/scoring-results/{uuid4()}")
        assert unknown.status_code == 404
        assert unknown.json()["error_code"] == "RESULT_NOT_FOUND"
