"""Tests for Business API Company details endpoints and snapshot resolution."""

import base64
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid7

import httpx
import pytest
import sqlalchemy as sa

from src.api.app import create_app
from src.common.settings import Settings
from src.db.models import Company, CompanyDetails


def _isolated_settings(url: sa.URL) -> Settings:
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
    )


def _unavailable_db_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Build settings pointing at an unreachable database port."""
    monkeypatch.setenv("DB_PASSWORD", "super-secret-password")
    return Settings(_env_file=None, db_port=1, db_pool_timeout=0.05)


@pytest.mark.anyio
async def test_create_company_details_validation_currency_and_unavailable_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate effective_at timezone, strict employees, EUR money, currency, and DB outage."""
    app = create_app(_unavailable_db_settings(monkeypatch))
    company_id = uuid7()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        naive_resp = await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-12-31T00:00:00",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
        )
        assert naive_resp.status_code == 422
        assert naive_resp.json()["error_code"] == "VALIDATION_ERROR"
        assert naive_resp.json()["details"][0]["field"] == "effective_at"
        assert naive_resp.json()["details"][0]["code"] == "TIMEZONE_REQUIRED"

        invalid_payloads = [
            {
                "effective_at": "2025-12-31",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
            {
                "effective_at": 1700000000,
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
            {
                "effective_at": True,
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 0,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": -5,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": True,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25.0,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": "25",
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": 1500000,
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1.5e6",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.123",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "annual_ebitda": 215000,
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "eur",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EU",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
                "source": "seed_data",
                "secret_extra": "secret-leak",
            },
        ]
        for payload in invalid_payloads:
            resp = await client.post(
                f"/api/v1/business/companies/{company_id}/details",
                json=payload,
            )
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "VALIDATION_ERROR"
            assert "secret-leak" not in resp.text

        usd_resp = await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "USD",
            },
        )
        assert usd_resp.status_code == 422
        assert usd_resp.json() == {
            "error_code": "UNSUPPORTED_CURRENCY",
            "error_message": "Only EUR is supported.",
            "request_id": usd_resp.headers["X-Request-ID"],
            "retryable": False,
            "details": [],
        }

        bad_uuid = await client.post(
            "/api/v1/business/companies/not-a-uuid/details",
            json={
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
        )
        assert bad_uuid.status_code == 422
        assert bad_uuid.json()["error_code"] == "VALIDATION_ERROR"

        db_down = await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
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
async def test_create_company_details_preserves_history_signs_future_and_scale(
    isolated_postgres_database: sa.URL,
) -> None:
    """Append snapshots with UTC normalization, signed amounts, future dates, and no scaling."""
    app = create_app(_isolated_settings(isolated_postgres_database))
    future_ts = (datetime.now(UTC) + timedelta(days=30)).replace(microsecond=0)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        missing = await client.post(
            f"/api/v1/business/companies/{uuid7()}/details",
            json={
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
        )
        assert missing.status_code == 404
        assert missing.json()["error_code"] == "COMPANY_NOT_FOUND"

        lookup = await client.post(
            "/api/v1/business/companies/lookup", json={"tax_id": "B92332146"}
        )
        assert lookup.status_code == 200
        company_id = lookup.json()["company_id"]

        async with app.state.db_engine.connect() as conn:
            initial_rows = (
                (
                    await conn.execute(
                        sa.select(CompanyDetails.__table__)
                        .join(Company, CompanyDetails.company_id == Company.id)
                        .where(Company.uuid == UUID(company_id))
                    )
                )
                .mappings()
                .all()
            )
        assert len(initial_rows) == 1

        # Timezone conversion (+02:00 -> Z), normalized money ("15" -> "15.00" with no 1000x scaling), omitted EBITDA.
        first_resp = await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-12-31T01:30:00+02:00",
                "employees": 12,
                "annual_revenue": "15",
                "currency": "EUR",
            },
        )
        assert first_resp.status_code == 201
        first_body = first_resp.json()
        assert UUID(first_body["snapshot_id"]).version == 7
        assert first_body["company_id"] == company_id
        assert first_body["effective_at"] == "2025-12-30T23:30:00Z"
        assert first_body["created_at"].endswith("Z")
        assert first_body["employees"] == 12
        assert first_body["annual_revenue"] == "15.00"
        assert first_body["annual_ebitda"] is None
        assert first_body["currency"] == "EUR"
        assert first_body["source"] == "internal"

        # Zero revenue, negative EBITDA, future observation.
        second_resp = await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": future_ts.isoformat().replace("+00:00", "Z"),
                "employees": 15,
                "annual_revenue": "-0.00",
                "annual_ebitda": "-45000.5",
                "currency": "EUR",
            },
        )
        assert second_resp.status_code == 201
        second_body = second_resp.json()
        assert second_body["annual_revenue"] == "0.00"
        assert second_body["annual_ebitda"] == "-45000.50"
        assert second_body["effective_at"] == future_ts.isoformat().replace(
            "+00:00", "Z"
        )
        assert second_body["source"] == "internal"

        # Negative revenue preserved for correction append.
        third_resp = await client.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-12-30T23:30:00Z",
                "employees": 13,
                "annual_revenue": "-1200",
                "annual_ebitda": None,
                "currency": "EUR",
            },
        )
        assert third_resp.status_code == 201
        assert third_resp.json()["annual_revenue"] == "-1200.00"
        assert third_resp.json()["annual_ebitda"] is None

        async with app.state.db_engine.connect() as conn:
            all_rows = (
                (
                    await conn.execute(
                        sa.select(CompanyDetails.__table__)
                        .join(Company, CompanyDetails.company_id == Company.id)
                        .where(Company.uuid == UUID(company_id))
                        .order_by(CompanyDetails.id.asc())
                    )
                )
                .mappings()
                .all()
            )
        assert len(all_rows) == 4
        assert all_rows[0] == initial_rows[0]


@pytest.mark.anyio
async def test_list_company_details_validation_and_unavailable_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate pagination limit, cursor, effective date range filters, and DB outage."""
    app = create_app(_unavailable_db_settings(monkeypatch))
    company_id = uuid7()

    bad_cursors = [
        "SECRET_BAD_CURSOR",
        "",
        base64.urlsafe_b64encode(b"{}").decode("ascii"),
        base64.urlsafe_b64encode(
            json.dumps({"effective_at": "2025-01-01T00:00:00", "id": 1}).encode()
        ).decode("ascii"),
        base64.urlsafe_b64encode(
            json.dumps({"ts": "2025-01-01T00:00:00", "id": 1}).encode()
        ).decode("ascii"),
        base64.urlsafe_b64encode(
            json.dumps({"ts": "2025-01-01T00:00:00Z", "id": True}).encode()
        ).decode("ascii"),
        base64.urlsafe_b64encode(
            json.dumps({"ts": "2025-01-01T00:00:00Z", "id": 0}).encode()
        ).decode("ascii"),
    ]

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        for bad_limit in ("0", "-1", "201", "abc"):
            resp = await client.get(
                f"/api/v1/business/companies/{company_id}/details",
                params={"limit": bad_limit},
            )
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "VALIDATION_ERROR"

        for param_name in ("effective_from", "effective_to"):
            naive_resp = await client.get(
                f"/api/v1/business/companies/{company_id}/details",
                params={param_name: "2025-12-31T00:00:00"},
            )
            assert naive_resp.status_code == 422
            assert naive_resp.json()["error_code"] == "VALIDATION_ERROR"
            assert naive_resp.json()["details"][0]["code"] == "TIMEZONE_REQUIRED"

        inverted_range = await client.get(
            f"/api/v1/business/companies/{company_id}/details",
            params={
                "effective_from": "2026-01-02T00:00:00Z",
                "effective_to": "2026-01-01T00:00:00Z",
            },
        )
        assert inverted_range.status_code == 422
        assert inverted_range.json()["error_code"] == "VALIDATION_ERROR"

        for bad_cursor in bad_cursors:
            resp = await client.get(
                f"/api/v1/business/companies/{company_id}/details",
                params={"cursor": bad_cursor},
            )
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "VALIDATION_ERROR"
            assert resp.json()["details"][0]["field"] == "cursor"
            assert resp.json()["details"][0]["code"] == "INVALID_CURSOR"
            assert "SECRET_BAD_CURSOR" not in resp.text

        db_down = await client.get(
            f"/api/v1/business/companies/{company_id}/details",
            params={"limit": 50},
        )
        assert db_down.status_code == 503
        assert db_down.json()["error_code"] == "DATABASE_UNAVAILABLE"
        assert "super-secret-password" not in db_down.text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_list_company_details_pagination_ordering_and_date_filters(
    isolated_postgres_database: sa.URL,
) -> None:
    """List snapshots with deterministic tie-breaking, cursor pagination, and date filters."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        missing = await client.get(f"/api/v1/business/companies/{uuid7()}/details")
        assert missing.status_code == 404
        assert missing.json()["error_code"] == "COMPANY_NOT_FOUND"

        created_company = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "B77778888",
                "name": "History Test SL",
                "ine_community_code": "13",
                "nace_code": "K",
            },
        )
        assert created_company.status_code == 201
        company_id = created_company.json()["company_id"]

        empty_resp = await client.get(
            f"/api/v1/business/companies/{company_id}/details"
        )
        assert empty_resp.status_code == 200
        assert empty_resp.json() == {"items": [], "next_cursor": None}

        # Create 5 snapshots including an effective_at tie and a future observation.
        snapshots = []
        payloads = [
            {
                "effective_at": "2024-01-01T00:00:00Z",
                "employees": 10,
                "annual_revenue": "100000.00",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-06-01T00:00:00Z",
                "employees": 20,
                "annual_revenue": "200000.00",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-06-01T00:00:00Z",
                "employees": 21,
                "annual_revenue": "210000.00",
                "currency": "EUR",
            },
            {
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 30,
                "annual_revenue": "300000.00",
                "currency": "EUR",
            },
            {
                "effective_at": "2099-01-01T00:00:00Z",
                "employees": 40,
                "annual_revenue": "400000.00",
                "currency": "EUR",
            },
        ]
        for payload in payloads:
            resp = await client.post(
                f"/api/v1/business/companies/{company_id}/details", json=payload
            )
            assert resp.status_code == 201
            snapshots.append(resp.json())

        # Expected DESC order: future (idx 4), 2025-12-31 (idx 3), tie higher-id (idx 2), tie lower-id (idx 1), 2024 (idx 0).
        expected_ids = [
            snapshots[4]["snapshot_id"],
            snapshots[3]["snapshot_id"],
            snapshots[2]["snapshot_id"],
            snapshots[1]["snapshot_id"],
            snapshots[0]["snapshot_id"],
        ]

        full_default = await client.get(
            f"/api/v1/business/companies/{company_id}/details"
        )
        assert full_default.status_code == 200
        assert [i["snapshot_id"] for i in full_default.json()["items"]] == expected_ids
        assert full_default.json()["next_cursor"] is None

        max_limit = await client.get(
            f"/api/v1/business/companies/{company_id}/details",
            params={"limit": 200},
        )
        assert max_limit.status_code == 200
        assert len(max_limit.json()["items"]) == 5

        # Paginate with limit=2 across 3 pages.
        page1 = await client.get(
            f"/api/v1/business/companies/{company_id}/details",
            params={"limit": 2},
        )
        assert page1.status_code == 200
        p1 = page1.json()
        assert [i["snapshot_id"] for i in p1["items"]] == expected_ids[0:2]
        assert p1["next_cursor"] is not None

        page2 = await client.get(
            f"/api/v1/business/companies/{company_id}/details",
            params={"limit": 2, "cursor": p1["next_cursor"]},
        )
        assert page2.status_code == 200
        p2 = page2.json()
        assert [i["snapshot_id"] for i in p2["items"]] == expected_ids[2:4]
        assert p2["next_cursor"] is not None

        page3 = await client.get(
            f"/api/v1/business/companies/{company_id}/details",
            params={"limit": 2, "cursor": p2["next_cursor"]},
        )
        assert page3.status_code == 200
        p3 = page3.json()
        assert [i["snapshot_id"] for i in p3["items"]] == expected_ids[4:5]
        assert p3["next_cursor"] is None

        # Effective date range filters with timezone offset conversion and inclusive bounds.
        filtered = await client.get(
            f"/api/v1/business/companies/{company_id}/details",
            params={
                "effective_from": "2025-06-01T02:00:00+02:00",
                "effective_to": "2025-12-31T00:00:00Z",
                "limit": 2,
            },
        )
        assert filtered.status_code == 200
        f1 = filtered.json()
        assert [i["snapshot_id"] for i in f1["items"]] == [
            snapshots[3]["snapshot_id"],
            snapshots[2]["snapshot_id"],
        ]
        assert f1["next_cursor"] is not None

        filtered_p2 = await client.get(
            f"/api/v1/business/companies/{company_id}/details",
            params={
                "effective_from": "2025-06-01T02:00:00+02:00",
                "effective_to": "2025-12-31T00:00:00Z",
                "limit": 2,
                "cursor": f1["next_cursor"],
            },
        )
        assert filtered_p2.status_code == 200
        f2 = filtered_p2.json()
        assert [i["snapshot_id"] for i in f2["items"]] == [
            snapshots[1]["snapshot_id"],
        ]
        assert f2["next_cursor"] is None


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_resolve_company_details_automatic_ties_ownership_future_and_currency(
    isolated_postgres_database: sa.URL,
) -> None:
    """Resolve snapshots as of receipt with tie-breaking, ownership, eligibility, and EUR check."""
    from src.api.company_details import resolve_company_details
    from src.api.errors import ApiError, ErrorCode

    app = create_app(_isolated_settings(isolated_postgres_database))
    t_past = datetime(2025, 1, 1, 0, 0, tzinfo=UTC)
    t_tie = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    t_as_of = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    t_future = datetime(2025, 6, 1, 12, 0, 1, tzinfo=UTC)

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
                    "tax_id": "B11110001",
                    "name": "Resolve Alpha SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            )
        ).json()["company_id"]
        company_b = (
            await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B11110002",
                    "name": "Resolve Beta SL",
                    "ine_community_code": "09",
                    "nace_code": "C",
                },
            )
        ).json()["company_id"]

        async with app.state.db_engine.connect() as conn:
            company_a_id = await conn.scalar(
                sa.select(Company.id).where(Company.uuid == UUID(company_a))
            )
            company_b_id = await conn.scalar(
                sa.select(Company.id).where(Company.uuid == UUID(company_b))
            )
            assert company_a_id is not None
            assert company_b_id is not None

            # 1. No snapshots -> COMPANY_DETAILS_MISSING (409).
            with pytest.raises(ApiError) as missing_exc:
                await resolve_company_details(conn, company_a_id, t_as_of)
            assert missing_exc.value.code is ErrorCode.COMPANY_DETAILS_MISSING
            assert missing_exc.value.http_status == 409

        # 2. Only a future snapshot -> COMPANY_DETAILS_MISSING (409) for automatic,
        # and COMPANY_DETAILS_NOT_EFFECTIVE (422) for explicit selection.
        future_snap = (
            await client.post(
                f"/api/v1/business/companies/{company_a}/details",
                json={
                    "effective_at": t_future.isoformat().replace("+00:00", "Z"),
                    "employees": 50,
                    "annual_revenue": "500000.00",
                    "currency": "EUR",
                },
            )
        ).json()

        async with app.state.db_engine.connect() as conn:
            with pytest.raises(ApiError) as only_future_exc:
                await resolve_company_details(conn, company_a_id, t_as_of)
            assert only_future_exc.value.code is ErrorCode.COMPANY_DETAILS_MISSING

            with pytest.raises(ApiError) as not_eff_exc:
                await resolve_company_details(
                    conn,
                    company_a_id,
                    t_as_of,
                    company_details_id=UUID(future_snap["snapshot_id"]),
                )
            assert not_eff_exc.value.code is ErrorCode.COMPANY_DETAILS_NOT_EFFECTIVE
            assert not_eff_exc.value.http_status == 422

        # 3. Append past snapshot and two tied snapshots at exact t_as_of boundary.
        past_snap = (
            await client.post(
                f"/api/v1/business/companies/{company_a}/details",
                json={
                    "effective_at": t_past.isoformat().replace("+00:00", "Z"),
                    "employees": 10,
                    "annual_revenue": "100000.00",
                    "currency": "EUR",
                },
            )
        ).json()
        tie_first = (
            await client.post(
                f"/api/v1/business/companies/{company_a}/details",
                json={
                    "effective_at": t_tie.isoformat().replace("+00:00", "Z"),
                    "employees": 20,
                    "annual_revenue": "200000.00",
                    "currency": "EUR",
                },
            )
        ).json()
        tie_second = (
            await client.post(
                f"/api/v1/business/companies/{company_a}/details",
                json={
                    "effective_at": t_tie.isoformat().replace("+00:00", "Z"),
                    "employees": 25,
                    "annual_revenue": "250000.00",
                    "annual_ebitda": "-1000.00",
                    "currency": "EUR",
                },
            )
        ).json()
        other_company_snap = (
            await client.post(
                f"/api/v1/business/companies/{company_b}/details",
                json={
                    "effective_at": t_past.isoformat().replace("+00:00", "Z"),
                    "employees": 5,
                    "annual_revenue": "50000.00",
                    "currency": "EUR",
                },
            )
        ).json()

        async with app.state.db_engine.connect() as conn:
            # Automatic resolution selects highest ID on effective_at == as_of tie.
            auto_resolved = await resolve_company_details(conn, company_a_id, t_as_of)
            assert auto_resolved.uuid == UUID(tie_second["snapshot_id"])
            assert auto_resolved.employees == 25
            assert auto_resolved.annual_revenue == Decimal("250000.00")
            assert auto_resolved.annual_ebitda == Decimal("-1000.00")
            assert auto_resolved.currency == "EUR"

            # Explicit selection can pick an earlier eligible snapshot.
            explicit_past = await resolve_company_details(
                conn,
                company_a_id,
                t_as_of,
                company_details_id=UUID(past_snap["snapshot_id"]),
            )
            assert explicit_past.uuid == UUID(past_snap["snapshot_id"])
            assert explicit_past.employees == 10

            # Explicit selection of earlier tied snapshot also works.
            explicit_tie_first = await resolve_company_details(
                conn,
                company_a_id,
                t_as_of,
                company_details_id=UUID(tie_first["snapshot_id"]),
            )
            assert explicit_tie_first.uuid == UUID(tie_first["snapshot_id"])

            # Unknown UUID or wrong Company -> COMPANY_DETAILS_NOT_FOUND (404).
            for bad_uuid in (uuid7(), UUID(other_company_snap["snapshot_id"])):
                with pytest.raises(ApiError) as not_found_exc:
                    await resolve_company_details(
                        conn,
                        company_a_id,
                        t_as_of,
                        company_details_id=bad_uuid,
                    )
                assert not_found_exc.value.code is ErrorCode.COMPANY_DETAILS_NOT_FOUND
                assert not_found_exc.value.http_status == 404

        # 4. Legacy/non-EUR snapshot stored in DB fails with UNSUPPORTED_CURRENCY (422).
        async with app.state.db_engine.begin() as conn:
            usd_snap_uuid = (
                await conn.execute(
                    sa.insert(CompanyDetails)
                    .values(
                        company_id=company_b_id,
                        effective_at=t_tie,
                        employees=12,
                        annual_revenue=Decimal("120000.00"),
                        currency="USD",
                        source="internal",
                    )
                    .returning(CompanyDetails.uuid)
                )
            ).scalar_one()

        async with app.state.db_engine.connect() as conn:
            with pytest.raises(ApiError) as auto_currency_exc:
                await resolve_company_details(conn, company_b_id, t_as_of)
            assert auto_currency_exc.value.code is ErrorCode.UNSUPPORTED_CURRENCY
            assert auto_currency_exc.value.http_status == 422

            with pytest.raises(ApiError) as explicit_currency_exc:
                await resolve_company_details(
                    conn,
                    company_b_id,
                    t_as_of,
                    company_details_id=usd_snap_uuid,
                )
            assert explicit_currency_exc.value.code is ErrorCode.UNSUPPORTED_CURRENCY
            assert explicit_currency_exc.value.http_status == 422

        # 5. NUMERIC(18, 2) max/min precision boundary persists without rounding.
        boundary_resp = await client.post(
            f"/api/v1/business/companies/{company_b}/details",
            json={
                "effective_at": "2025-12-31T00:00:00Z",
                "employees": 1,
                "annual_revenue": "9999999999999999.99",
                "annual_ebitda": "-9999999999999999.99",
                "currency": "EUR",
            },
        )
        assert boundary_resp.status_code == 201
        assert boundary_resp.json()["annual_revenue"] == "9999999999999999.99"
        assert boundary_resp.json()["annual_ebitda"] == "-9999999999999999.99"
        assert UUID(boundary_resp.headers["X-Request-ID"]).version == 7


@pytest.mark.anyio
async def test_details_openapi_and_naive_as_of_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expose details routes in Business OpenAPI and reject naive as_of in helper."""
    from unittest.mock import AsyncMock

    from src.api.company_details import resolve_company_details

    app = create_app(_unavailable_db_settings(monkeypatch))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        business_openapi = (await client.get("/api/v1/business/openapi.json")).json()
        scoring_openapi = (await client.get("/api/v1/scoring/openapi.json")).json()

    details_path = "/api/v1/business/companies/{company_id}/details"
    assert details_path in business_openapi["paths"]
    assert {"post", "get"}.issubset(business_openapi["paths"][details_path])
    assert details_path not in scoring_openapi["paths"]

    with pytest.raises(ValueError, match="timezone-aware"):
        await resolve_company_details(AsyncMock(), 1, datetime(2025, 1, 1, 0, 0))
