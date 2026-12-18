"""Tests for Business API company registration, lookup, patch, and reference lists."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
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
async def test_regions_and_sectors_return_503_when_database_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return 503 DATABASE_UNAVAILABLE without leaking secrets when DB is unreachable."""
    app = create_app(_unavailable_db_settings(monkeypatch))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        regions_resp = await client.get("/api/v1/business/regions")
        sectors_resp = await client.get("/api/v1/business/sectors")

    for resp in (regions_resp, sectors_resp):
        assert resp.status_code == 503
        assert resp.json() == {
            "error_code": "DATABASE_UNAVAILABLE",
            "error_message": "The database is temporarily unavailable.",
            "request_id": resp.headers["X-Request-ID"],
            "retryable": True,
            "details": [],
        }
        assert "super-secret-password" not in resp.text
        assert "wcrs_app" not in resp.text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_list_regions_and_sectors_preserves_leading_zeroes(
    isolated_postgres_database: sa.URL,
) -> None:
    """Return complete ordered Region and Sector reference lists with string codes."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        regions_resp = await client.get("/api/v1/business/regions")
        sectors_resp = await client.get("/api/v1/business/sectors")

    assert regions_resp.status_code == 200
    assert regions_resp.json() == {
        "items": [
            {"ine_community_code": "01", "name": "Andalucia"},
            {"ine_community_code": "09", "name": "Catalunya"},
            {"ine_community_code": "10", "name": "Valencia"},
            {"ine_community_code": "12", "name": "Galicia"},
            {"ine_community_code": "13", "name": "Madrid"},
            {"ine_community_code": "16", "name": "Pais Vasco"},
        ]
    }

    assert sectors_resp.status_code == 200
    assert sectors_resp.json() == {
        "items": [
            {"nace_code": "C", "name": "Manufacturing"},
            {"nace_code": "F", "name": "Construction"},
            {"nace_code": "G", "name": "Wholesale and retail trade"},
            {
                "nace_code": "K",
                "name": "Telecommunications and information technology",
            },
            {
                "nace_code": "N",
                "name": "Professional, scientific and technical activities",
            },
        ]
    }


@pytest.mark.anyio
async def test_create_company_validation_and_unavailable_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate tax_id, name, incorporation_date, codes, extra fields, and DB outage."""
    app = create_app(_unavailable_db_settings(monkeypatch))
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).date().isoformat()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        invalid_cases = [
            {
                "tax_id": "B1234567",
                "name": "Valid Name",
                "ine_community_code": "09",
                "nace_code": "K",
            },
            {
                "tax_id": "B123456789",
                "name": "Valid Name",
                "ine_community_code": "09",
                "nace_code": "K",
            },
            {
                "tax_id": "B-1234567",
                "name": "Valid Name",
                "ine_community_code": "09",
                "nace_code": "K",
            },
            {
                "tax_id": "B1234567Ñ",
                "name": "Valid Name",
                "ine_community_code": "09",
                "nace_code": "K",
            },
            {
                "tax_id": 123456789,
                "name": "Valid Name",
                "ine_community_code": "09",
                "nace_code": "K",
            },
            {
                "tax_id": "B12345678",
                "name": "   ",
                "ine_community_code": "09",
                "nace_code": "K",
            },
            {
                "tax_id": "B12345678",
                "name": "Valid Name",
                "incorporation_date": tomorrow,
                "ine_community_code": "09",
                "nace_code": "K",
            },
            {
                "tax_id": "B12345678",
                "name": "Valid Name",
                "incorporation_date": 12345,
                "ine_community_code": "09",
                "nace_code": "K",
            },
            {
                "tax_id": "B12345678",
                "name": "Valid Name",
                "ine_community_code": 9,
                "nace_code": "K",
            },
            {
                "tax_id": "B12345678",
                "name": "Valid Name",
                "ine_community_code": " ",
                "nace_code": "K",
            },
            {
                "tax_id": "B12345678",
                "name": "Valid Name",
                "ine_community_code": "09",
                "nace_code": "",
            },
            {
                "tax_id": "B12345678",
                "name": "Valid Name",
                "ine_community_code": "09",
                "nace_code": "K",
                "unexpected": "secret",
            },
        ]

        for payload in invalid_cases:
            resp = await client.post("/api/v1/business/companies", json=payload)
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "VALIDATION_ERROR"
            assert "secret" not in resp.text

        db_down = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "b12345678",
                "name": "Example Company SL",
                "incorporation_date": "2015-03-12",
                "ine_community_code": "09",
                "nace_code": "K",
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
async def test_create_company_normalization_codes_and_duplicates(
    isolated_postgres_database: sa.URL,
) -> None:
    """Register companies, enforce region/sector codes, and map duplicate tax IDs to 409."""
    app = create_app(_isolated_settings(isolated_postgres_database))
    today_utc = datetime.now(UTC).date().isoformat()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        created = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "  b12345678  ",
                "name": "  Example Company SL  ",
                "incorporation_date": "2015-03-12",
                "ine_community_code": "09",
                "nace_code": "K",
            },
        )
        assert created.status_code == 201
        body = created.json()
        assert UUID(body["company_id"]).version == 7
        assert body["tax_id"] == "B12345678"
        assert body["name"] == "Example Company SL"
        assert body["incorporation_date"] == "2015-03-12"
        assert body["ine_community_code"] == "09"
        assert body["region_name"] == "Catalunya"
        assert body["nace_code"] == "K"
        assert body["sector_name"] == "Telecommunications and information technology"
        assert body["created_at"].endswith("Z")
        assert body["modified_at"].endswith("Z")

        null_date_resp = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "C87654321",
                "name": "No Date SL",
                "ine_community_code": "01",
                "nace_code": "C",
            },
        )
        assert null_date_resp.status_code == 201
        assert null_date_resp.json()["incorporation_date"] is None
        assert null_date_resp.json()["ine_community_code"] == "01"

        today_date_resp = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "D11112222",
                "name": "Today SL",
                "incorporation_date": today_utc,
                "ine_community_code": "13",
                "nace_code": "F",
            },
        )
        assert today_date_resp.status_code == 201
        assert today_date_resp.json()["incorporation_date"] == today_utc

        for bad_region in ("99", "9"):
            resp = await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "E00001111",
                    "name": "Bad Region SL",
                    "ine_community_code": bad_region,
                    "nace_code": "K",
                },
            )
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "INVALID_REGION"

        for bad_sector in ("ZZ", "k"):
            resp = await client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "E00001111",
                    "name": "Bad Sector SL",
                    "ine_community_code": "13",
                    "nace_code": bad_sector,
                },
            )
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "INVALID_SECTOR"

        dup_new = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "b12345678",
                "name": "Duplicate SL",
                "ine_community_code": "13",
                "nace_code": "K",
            },
        )
        assert dup_new.status_code == 409
        assert dup_new.json()["error_code"] == "COMPANY_ALREADY_EXISTS"

        dup_seeded = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": " b92332146 ",
                "name": "Duplicate Seeded SL",
                "ine_community_code": "09",
                "nace_code": "K",
            },
        )
        assert dup_seeded.status_code == 409
        assert dup_seeded.json()["error_code"] == "COMPANY_ALREADY_EXISTS"


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_concurrent_duplicate_company_registration_returns_one_201_and_one_409(
    isolated_postgres_database: sa.URL,
) -> None:
    """Concurrent POST /companies with the same normalized tax_id yields one 201 and one 409."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        first, second = await asyncio.gather(
            client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": " z99998888 ",
                    "name": "Concurrent First SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            ),
            client.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "Z99998888",
                    "name": "Concurrent Second SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            ),
        )

    statuses = sorted([first.status_code, second.status_code])
    assert statuses == [201, 409]
    conflict = first if first.status_code == 409 else second
    assert conflict.json()["error_code"] == "COMPANY_ALREADY_EXISTS"


@pytest.mark.anyio
async def test_get_and_lookup_company_validation_and_unavailable_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate path UUID, lookup Tax ID body, extra fields, and DB outage."""
    app = create_app(_unavailable_db_settings(monkeypatch))
    missing_id = uuid7()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        bad_uuid = await client.get("/api/v1/business/companies/not-a-uuid")
        bad_lookup_short = await client.post(
            "/api/v1/business/companies/lookup", json={"tax_id": "B123"}
        )
        bad_lookup_extra = await client.post(
            "/api/v1/business/companies/lookup",
            json={"tax_id": "B12345678", "extra": "secret"},
        )
        db_down_get = await client.get(f"/api/v1/business/companies/{missing_id}")
        db_down_lookup = await client.post(
            "/api/v1/business/companies/lookup", json={"tax_id": "b12345678"}
        )

    assert bad_uuid.status_code == 422
    assert bad_uuid.json()["error_code"] == "VALIDATION_ERROR"
    assert bad_lookup_short.status_code == 422
    assert bad_lookup_short.json()["error_code"] == "VALIDATION_ERROR"
    assert bad_lookup_extra.status_code == 422
    assert bad_lookup_extra.json()["error_code"] == "VALIDATION_ERROR"
    assert "secret" not in bad_lookup_extra.text

    for resp in (db_down_get, db_down_lookup):
        assert resp.status_code == 503
        assert resp.json()["error_code"] == "DATABASE_UNAVAILABLE"
        assert "super-secret-password" not in resp.text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_get_and_lookup_seeded_and_created_companies(
    isolated_postgres_database: sa.URL,
) -> None:
    """Lookup seeded/created companies by UUID and normalized Tax ID, returning 404 when absent."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        seeded_lookup = await client.post(
            "/api/v1/business/companies/lookup",
            json={"tax_id": "  b92332146  "},
        )
        assert seeded_lookup.status_code == 200
        seeded = seeded_lookup.json()
        assert UUID(seeded["company_id"]).version == 7
        assert seeded["tax_id"] == "B92332146"
        assert seeded["name"] == "Company 0000 S.L."
        assert seeded["incorporation_date"] == "2023-06-27"
        assert seeded["ine_community_code"] == "09"
        assert seeded["region_name"] == "Catalunya"
        assert seeded["nace_code"] == "K"
        assert seeded["sector_name"] == "Telecommunications and information technology"
        assert seeded["created_at"].endswith("Z")
        assert seeded["modified_at"].endswith("Z")

        seeded_get = await client.get(
            f"/api/v1/business/companies/{seeded['company_id']}"
        )
        assert seeded_get.status_code == 200
        assert seeded_get.json() == seeded

        created = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "F55556666",
                "name": "Fresh Lookup SL",
                "incorporation_date": "2018-05-01",
                "ine_community_code": "16",
                "nace_code": "N",
            },
        )
        assert created.status_code == 201
        created_body = created.json()

        fetched_by_id = await client.get(
            f"/api/v1/business/companies/{created_body['company_id']}"
        )
        fetched_by_tax = await client.post(
            "/api/v1/business/companies/lookup",
            json={"tax_id": "f55556666"},
        )
        assert fetched_by_id.status_code == 200
        assert fetched_by_tax.status_code == 200
        assert fetched_by_id.json() == created_body
        assert fetched_by_tax.json() == created_body

        missing_get = await client.get(f"/api/v1/business/companies/{uuid7()}")
        missing_lookup = await client.post(
            "/api/v1/business/companies/lookup",
            json={"tax_id": "Z00000000"},
        )
        assert missing_get.status_code == 404
        assert missing_get.json()["error_code"] == "COMPANY_NOT_FOUND"
        assert missing_lookup.status_code == 404
        assert missing_lookup.json()["error_code"] == "COMPANY_NOT_FOUND"


@pytest.mark.anyio
async def test_patch_company_validation_and_unavailable_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject empty patches, immutable/unknown fields, null non-nullables, and map DB outages."""
    app = create_app(_unavailable_db_settings(monkeypatch))
    company_id = uuid7()
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).date().isoformat()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        invalid_patches = [
            {},
            {"tax_id": "B99999999"},
            {"name": "Updated SL", "tax_id": "B99999999"},
            {"annual_revenue": "1000.00"},
            {"name": None},
            {"ine_community_code": None},
            {"nace_code": None},
            {"name": "   "},
            {"incorporation_date": tomorrow},
            {"ine_community_code": 13},
            {"nace_code": " "},
        ]
        for payload in invalid_patches:
            resp = await client.patch(
                f"/api/v1/business/companies/{company_id}", json=payload
            )
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "VALIDATION_ERROR"

        bad_uuid = await client.patch(
            "/api/v1/business/companies/not-a-uuid",
            json={"name": "Valid Name"},
        )
        assert bad_uuid.status_code == 422
        assert bad_uuid.json()["error_code"] == "VALIDATION_ERROR"

        db_down = await client.patch(
            f"/api/v1/business/companies/{company_id}",
            json={"name": "Valid Name"},
        )

    assert db_down.status_code == 503
    assert db_down.json()["error_code"] == "DATABASE_UNAVAILABLE"
    assert "super-secret-password" not in db_down.text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_patch_company_updates_fields_and_preserves_snapshots(
    isolated_postgres_database: sa.URL,
) -> None:
    """Update allowed Company fields, advance modified_at, and leave snapshots intact."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        lookup = await client.post(
            "/api/v1/business/companies/lookup", json={"tax_id": "B92332146"}
        )
        assert lookup.status_code == 200
        before = lookup.json()
        company_id = before["company_id"]

        async with app.state.db_engine.connect() as conn:
            snapshots_before = (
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
        assert len(snapshots_before) == 1

        # Partial update: name and region/sector with leading zeroes.
        patch_one = await client.patch(
            f"/api/v1/business/companies/{company_id}",
            json={
                "name": "  Renamed Company SL  ",
                "ine_community_code": "01",
                "nace_code": "C",
            },
        )
        assert patch_one.status_code == 200
        after_one = patch_one.json()
        assert after_one["company_id"] == company_id
        assert after_one["tax_id"] == before["tax_id"]
        assert after_one["name"] == "Renamed Company SL"
        assert after_one["incorporation_date"] == before["incorporation_date"]
        assert after_one["ine_community_code"] == "01"
        assert after_one["region_name"] == "Andalucia"
        assert after_one["nace_code"] == "C"
        assert after_one["sector_name"] == "Manufacturing"
        assert after_one["created_at"] == before["created_at"]
        assert datetime.fromisoformat(
            after_one["modified_at"]
        ) > datetime.fromisoformat(before["modified_at"])

        # Partial update: clear incorporation_date to null, then set a valid date.
        patch_two = await client.patch(
            f"/api/v1/business/companies/{company_id}",
            json={"incorporation_date": None},
        )
        assert patch_two.status_code == 200
        after_two = patch_two.json()
        assert after_two["incorporation_date"] is None
        assert after_two["name"] == "Renamed Company SL"
        assert datetime.fromisoformat(
            after_two["modified_at"]
        ) > datetime.fromisoformat(after_one["modified_at"])

        patch_three = await client.patch(
            f"/api/v1/business/companies/{company_id}",
            json={"incorporation_date": "2020-01-15"},
        )
        assert patch_three.status_code == 200
        after_three = patch_three.json()
        assert after_three["incorporation_date"] == "2020-01-15"
        assert after_three["tax_id"] == before["tax_id"]
        assert datetime.fromisoformat(
            after_three["modified_at"]
        ) > datetime.fromisoformat(after_two["modified_at"])
        assert UUID(patch_three.headers["X-Request-ID"]).version == 7

        async with app.state.db_engine.connect() as conn:
            snapshots_after = (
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
        assert snapshots_after == snapshots_before

        bad_region = await client.patch(
            f"/api/v1/business/companies/{company_id}",
            json={"ine_community_code": "99"},
        )
        assert bad_region.status_code == 422
        assert bad_region.json()["error_code"] == "INVALID_REGION"

        bad_sector = await client.patch(
            f"/api/v1/business/companies/{company_id}",
            json={"nace_code": "ZZ"},
        )
        assert bad_sector.status_code == 422
        assert bad_sector.json()["error_code"] == "INVALID_SECTOR"

        missing = await client.patch(
            f"/api/v1/business/companies/{uuid7()}",
            json={"ine_community_code": "99"},
        )
        assert missing.status_code == 404
        assert missing.json()["error_code"] == "COMPANY_NOT_FOUND"
