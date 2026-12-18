"""Tests for FastAPI application lifespan, OpenAPI surfaces, and health probes."""

import os

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from src.api.app import create_app
from src.common.settings import Settings


def _test_settings(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> Settings:
    """Build isolated settings without reading the local .env file."""
    monkeypatch.setenv("DB_PASSWORD", "super-secret-password")
    return Settings(_env_file=None, **overrides)


@pytest.mark.anyio
async def test_lifespan_initializes_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start and cleanly dispose the database engine across app lifespan."""
    settings = _test_settings(monkeypatch, db_port=1)
    app = create_app(settings)
    disposed: list[AsyncEngine] = []
    original_dispose = AsyncEngine.dispose

    async def tracked_dispose(self: AsyncEngine, close: bool = True) -> None:
        disposed.append(self)
        await original_dispose(self, close=close)

    monkeypatch.setattr(AsyncEngine, "dispose", tracked_dispose)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        assert app.state.settings is settings
        engine = app.state.db_engine
        response = await client.get("/health/live")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    assert disposed == [engine]


@pytest.mark.anyio
async def test_three_separate_openapi_surfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Serve isolated OpenAPI schemas and Swagger UI docs for each API group."""
    app = create_app(_test_settings(monkeypatch, db_port=1))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        business_schema = await client.get("/api/v1/business/openapi.json")
        scoring_schema = await client.get("/api/v1/scoring/openapi.json")
        operational_schema = await client.get("/openapi.json")

        assert business_schema.status_code == 200
        assert scoring_schema.status_code == 200
        assert operational_schema.status_code == 200

        business_json = business_schema.json()
        scoring_json = scoring_schema.json()
        operational_json = operational_schema.json()

        assert "Business" in business_json["info"]["title"]
        assert "Scoring" in scoring_json["info"]["title"]
        assert "Operational" in operational_json["info"]["title"]

        assert "/health/live" in operational_json["paths"]
        assert "/health/ready" in operational_json["paths"]
        assert "/health/live" not in business_json["paths"]
        assert "/health/live" not in scoring_json["paths"]

        for prefix in ("/api/v1/business", "/api/v1/scoring"):
            assert all(not p.startswith(prefix) for p in operational_json["paths"])

        assert all(not p.startswith("/api/v1/scoring") for p in business_json["paths"])
        assert all("scoring-" not in p for p in business_json["paths"])
        assert all(not p.startswith("/api/v1/business") for p in scoring_json["paths"])

        expected_scoring_paths = {
            "/api/v1/scoring/scoring-submissions",
            "/api/v1/scoring/scoring-submissions/{submission_id}",
            "/api/v1/scoring/scoring-results",
            "/api/v1/scoring/scoring-results/{result_id}",
        }
        assert expected_scoring_paths.issubset(scoring_json["paths"])

        business_docs = await client.get("/api/v1/business/docs")
        scoring_docs = await client.get("/api/v1/scoring/docs")
        operational_docs = await client.get("/operational/docs")

        assert business_docs.status_code == 200
        assert "/api/v1/business/openapi.json" in business_docs.text
        assert scoring_docs.status_code == 200
        assert "/api/v1/scoring/openapi.json" in scoring_docs.text
        assert operational_docs.status_code == 200
        assert "/openapi.json" in operational_docs.text


@pytest.mark.anyio
async def test_combined_openapi_surface_groups_all_apis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Serve a combined OpenAPI schema and Swagger UI at /all with all three sections."""
    app = create_app(_test_settings(monkeypatch, db_port=1))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        combined_schema = await client.get("/all/openapi.json")
        root_docs = await client.get("/docs")
        combined_docs = await client.get("/all/docs")

        assert combined_schema.status_code == 200
        assert root_docs.status_code == 200
        assert "/all/openapi.json" in root_docs.text
        assert combined_docs.status_code == 200
        assert "/all/openapi.json" in combined_docs.text

        combined_json = combined_schema.json()
        assert "All APIs" in combined_json["info"]["title"]

        paths = combined_json["paths"]
        assert "/health/live" in paths
        assert any(p.startswith("/api/v1/business") for p in paths)
        assert any(p.startswith("/api/v1/scoring") for p in paths)

        tags = {
            tag
            for path_item in paths.values()
            for op in path_item.values()
            if isinstance(op, dict)
            for tag in op.get("tags", [])
        }
        assert {"business", "scoring", "operational"}.issubset(tags)

        for path, path_item in paths.items():
            if "scoring-" in path:
                assert path.startswith("/api/v1/scoring/")
                for op in path_item.values():
                    if isinstance(op, dict):
                        op_tags = op.get("tags", [])
                        assert "scoring" in op_tags
                        assert "business" not in op_tags


@pytest.mark.anyio
async def test_readiness_returns_503_and_redacts_credentials_when_db_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Return 503 when PostgreSQL is unreachable and keep secrets out of output."""
    settings = _test_settings(monkeypatch, db_port=1, db_pool_timeout=0.05)
    app = create_app(settings)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        response = await client.get("/health/ready")
        assert response.status_code == 503
        assert response.json() == {"status": "not_ready"}

    captured = capsys.readouterr()
    assert "super-secret-password" not in captured.out
    assert "super-secret-password" not in captured.err
    assert "super-secret-password" not in response.text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a seeded PostgreSQL 18 Compose test database",
)
@pytest.mark.anyio
async def test_readiness_and_app_role_against_postgres() -> None:
    """Verify /health/ready succeeds and the app engine connects as wcrs_app."""
    settings = Settings()
    app = create_app(settings)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        live = await client.get("/health/live")
        ready = await client.get("/health/ready")
        assert live.status_code == 200
        assert ready.status_code == 200
        assert ready.json() == {"status": "ready"}

        async with app.state.db_engine.connect() as conn:
            role = await conn.scalar(sa.select(sa.func.current_user()))
            assert role == "wcrs_app"
