"""Tests for Scoring API raw predictions (`POST /api/v1/scoring/predictions`)."""

import os
import time
from uuid import uuid4, uuid7

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr

from src.api.app import create_app
from src.common.settings import Settings
from src.db.models import (
    ModelDeployment,
    ModelVersion,
    ScoringResult,
    ScoringSubmission,
)
from src.scoring.contracts import ModelInput, ModelOutput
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
async def test_raw_prediction_validation_currency_and_db_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate strict request schema, EUR currency, and 503 DATABASE_UNAVAILABLE."""
    app = create_app(_unavailable_db_settings(monkeypatch))
    valid_body = {
        "annual_revenue": "1500000.00",
        "employees": 25,
        "requested_amount": "250000.00",
        "currency": "EUR",
    }

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Non-positive requested_amount -> 422 VALIDATION_ERROR with MUST_BE_POSITIVE.
        for bad_amount in ("0", "0.00", "-0.00", "-100.00"):
            resp = await client.post(
                "/api/v1/scoring/predictions",
                json={**valid_body, "requested_amount": bad_amount},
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

        # Invalid field types/formats and unknown fields -> 422 VALIDATION_ERROR without echo.
        invalid_payloads: list[dict[str, object]] = [
            {**valid_body, "annual_revenue": 1500000},
            {**valid_body, "annual_revenue": "1.5e6"},
            {**valid_body, "annual_revenue": "1500000.123"},
            {**valid_body, "annual_revenue": "1,500,000.00"},
            {**valid_body, "employees": 0},
            {**valid_body, "employees": -1},
            {**valid_body, "employees": True},
            {**valid_body, "employees": 25.0},
            {**valid_body, "employees": "25"},
            {**valid_body, "requested_amount": 250000},
            {**valid_body, "currency": "eur"},
            {**valid_body, "currency": "EU"},
            {**valid_body, "model_version": "not-a-uuid"},
            {**valid_body, "extra_field": "secret-leak"},
        ]
        for payload in invalid_payloads:
            resp = await client.post("/api/v1/scoring/predictions", json=payload)
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "VALIDATION_ERROR"
            assert "secret-leak" not in resp.text

        # Non-EUR 3-letter currency -> 422 UNSUPPORTED_CURRENCY.
        usd_resp = await client.post(
            "/api/v1/scoring/predictions",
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

        # Unavailable DB -> 503 DATABASE_UNAVAILABLE without secrets.
        for body in (valid_body, {**valid_body, "model_version": str(uuid7())}):
            down_resp = await client.post("/api/v1/scoring/predictions", json=body)
            assert down_resp.status_code == 503
            assert down_resp.json()["error_code"] == "DATABASE_UNAVAILABLE"
            assert down_resp.json()["retryable"] is True
            assert "super-secret-password" not in down_resp.text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_raw_prediction_spec_example_versions_and_zero_history(
    isolated_postgres_database: sa.URL,
) -> None:
    """Compare candidate vs seeded versions per spec example and write no scoring history."""
    app = create_app(_isolated_settings(isolated_postgres_database))
    seeded_version_id = "01a28607-4fe5-7155-bc94-3bc911114feb"
    spec_inputs = {
        "annual_revenue": "1500000.00",
        "employees": 25,
        "requested_amount": "250000.00",
        "currency": "EUR",
    }

    async def _history_counts() -> tuple[int, int]:
        async with app.state.db_engine.connect() as conn:
            subs = await conn.scalar(
                sa.select(sa.func.count()).select_from(ScoringSubmission)
            )
            results = await conn.scalar(
                sa.select(sa.func.count()).select_from(ScoringResult)
            )
            assert subs is not None and results is not None
            return int(subs), int(results)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        assert await _history_counts() == (0, 0)

        # Register candidate model version with 0.15 ceiling (does not change active model).
        models_resp = await client.get("/api/v1/scoring/models")
        assert models_resp.status_code == 200
        model_id = models_resp.json()["items"][0]["model_id"]

        candidate_resp = await client.post(
            "/api/v1/scoring/model-versions",
            json={
                "model_id": model_id,
                "implementation": "heuristic_v1",
                "training_dataset_version": "0.0.1",
                "params": {
                    "revenue_per_employee_floor": "45000",
                    "requested_to_revenue_ceiling": "0.15",
                },
            },
        )
        assert candidate_resp.status_code == 201
        candidate_version_id = candidate_resp.json()["version_id"]

        # Spec worked example: candidate 0.15 ceiling -> high_risk, null score.
        cand_pred = await client.post(
            "/api/v1/scoring/predictions",
            json={**spec_inputs, "model_version": candidate_version_id},
        )
        assert cand_pred.status_code == 200
        assert cand_pred.json() == {
            "risk_label": "high_risk",
            "risk_score": None,
            "model_version": candidate_version_id,
        }

        # Active model (omitted model_version and explicit null) -> seeded 0.20 ceiling -> low_risk.
        for extra in ({}, {"model_version": None}):
            active_pred = await client.post(
                "/api/v1/scoring/predictions",
                json={**spec_inputs, **extra},
            )
            assert active_pred.status_code == 200
            assert active_pred.json() == {
                "risk_label": "low_risk",
                "risk_score": None,
                "model_version": seeded_version_id,
            }

        # Explicit seeded version also works.
        seeded_pred = await client.post(
            "/api/v1/scoring/predictions",
            json={**spec_inputs, "model_version": seeded_version_id},
        )
        assert seeded_pred.status_code == 200
        assert seeded_pred.json()["risk_label"] == "low_risk"
        assert seeded_pred.json()["model_version"] == seeded_version_id

        # Non-positive annual_revenue -> 422 MODEL_INPUT_INVALID, still zero history.
        for zero_or_neg in ("0.00", "-1000.00"):
            bad_rev = await client.post(
                "/api/v1/scoring/predictions",
                json={**spec_inputs, "annual_revenue": zero_or_neg},
            )
            assert bad_rev.status_code == 422
            assert bad_rev.json()["error_code"] == "MODEL_INPUT_INVALID"

        # Unknown model_version -> 404 MODEL_VERSION_NOT_FOUND.
        missing_ver = await client.post(
            "/api/v1/scoring/predictions",
            json={**spec_inputs, "model_version": str(uuid4())},
        )
        assert missing_ver.status_code == 404
        assert missing_ver.json()["error_code"] == "MODEL_VERSION_NOT_FOUND"

        assert await _history_counts() == (0, 0)


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_raw_prediction_model_errors_and_unavailable_deployment(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: PostgresTestSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover MODEL_UNAVAILABLE, version load errors, execution errors, and timeout with zero history."""
    app = create_app(_isolated_settings(isolated_postgres_database, model_timeout=0.05))
    spec_inputs = {
        "annual_revenue": "1500000.00",
        "employees": 25,
        "requested_amount": "250000.00",
        "currency": "EUR",
    }

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        models_resp = await client.get("/api/v1/scoring/models")
        model_id = models_resp.json()["items"][0]["model_id"]
        v2_resp = await client.post(
            "/api/v1/scoring/model-versions",
            json={
                "model_id": model_id,
                "implementation": "heuristic_v1",
                "training_dataset_version": "0.0.1",
                "params": {
                    "revenue_per_employee_floor": "45000",
                    "requested_to_revenue_ceiling": "0.15",
                },
            },
        )
        assert v2_resp.status_code == 201
        v2_id = v2_resp.json()["version_id"]

        # Model execution failure -> 500 MODEL_EXECUTION_FAILED without secret leak.
        from uuid import UUID

        from sqlalchemy.ext.asyncio import create_async_engine

        v2_uuid = UUID(v2_id)

        class ExplodingModel:
            def predict(self, features: ModelInput) -> ModelOutput:
                raise RuntimeError("RAW_MODEL_SECRET")

        app.state.model_cache.put(v2_uuid, ExplodingModel())  # type: ignore[arg-type]
        exec_fail = await client.post(
            "/api/v1/scoring/predictions",
            json={**spec_inputs, "model_version": v2_id},
        )
        assert exec_fail.status_code == 500
        assert exec_fail.json()["error_code"] == "MODEL_EXECUTION_FAILED"
        assert "RAW_MODEL_SECRET" not in exec_fail.text

        # Invalid output -> 500 MODEL_OUTPUT_INVALID.
        class InvalidOutputModel:
            def predict(self, features: ModelInput) -> ModelOutput:
                return ModelOutput.model_construct(risk_label="low_risk", risk_score=float("nan"))

        app.state.model_cache.put(v2_uuid, InvalidOutputModel())  # type: ignore[arg-type]
        bad_out = await client.post(
            "/api/v1/scoring/predictions",
            json={**spec_inputs, "model_version": v2_id},
        )
        assert bad_out.status_code == 500
        assert bad_out.json()["error_code"] == "MODEL_OUTPUT_INVALID"

        # Timeout -> 503 MODEL_TIMEOUT.
        class SlowModel:
            def predict(self, features: ModelInput) -> ModelOutput:
                time.sleep(0.08)
                return ModelOutput(risk_label="low_risk")

        app.state.model_cache.put(v2_uuid, SlowModel())  # type: ignore[arg-type]
        timed_out = await client.post(
            "/api/v1/scoring/predictions",
            json={**spec_inputs, "model_version": v2_id},
        )
        assert timed_out.status_code == 503
        assert timed_out.json()["error_code"] == "MODEL_TIMEOUT"
        assert timed_out.json()["retryable"] is True

        # Version loading failures via tampered DB rows (incompatible implementation, bad hash, init failure)
        migrator_url = isolated_postgres_database.set(
            username="wcrs_migrator",
            password=postgres_test_settings.migrator_password.get_secret_value(),
        )
        migrator_engine = create_async_engine(migrator_url)
        try:
            async with migrator_engine.begin() as conn:
                model_pk = await conn.scalar(sa.select(ModelVersion.model_id).limit(1))
                incompat_ver = (
                    await conn.execute(
                        sa.insert(ModelVersion)
                        .values(
                            model_id=model_pk,
                            implementation="src.scoring.future.NextGenModel",
                            code_version="0" * 40,
                            params={"revenue_per_employee_floor": "40000", "requested_to_revenue_ceiling": "0.20"},
                            artifact_uri=None,
                            artifact_hash=b"\x01" * 32,
                            artifact_format="json",
                            training_dataset_version="0.0.1",
                        )
                        .returning(ModelVersion.version)
                    )
                ).scalar_one()
                bad_hash_ver = (
                    await conn.execute(
                        sa.insert(ModelVersion)
                        .values(
                            model_id=model_pk,
                            implementation="src.scoring.heuristic.HeuristicRiskModel",
                            code_version="b096312b22570259027a8ee147d312bffec8d7ca",
                            params={"revenue_per_employee_floor": "40000", "requested_to_revenue_ceiling": "0.20"},
                            artifact_uri=None,
                            artifact_hash=b"\x02" * 32,
                            artifact_format="json",
                            training_dataset_version="0.0.1",
                        )
                        .returning(ModelVersion.version)
                    )
                ).scalar_one()

            incompat_resp = await client.post(
                "/api/v1/scoring/predictions",
                json={**spec_inputs, "model_version": str(incompat_ver)},
            )
            assert incompat_resp.status_code == 422
            assert incompat_resp.json()["error_code"] == "INCOMPATIBLE_MODEL_IMPLEMENTATION"

            bad_hash_resp = await client.post(
                "/api/v1/scoring/predictions",
                json={**spec_inputs, "model_version": str(bad_hash_ver)},
            )
            assert bad_hash_resp.status_code == 422
            assert bad_hash_resp.json()["error_code"] == "MODEL_INTEGRITY_CHECK_FAILED"

            # Simulate MODEL_LOADING_FAILED when verifying an uncached valid version.
            v3_resp = await client.post(
                "/api/v1/scoring/model-versions",
                json={
                    "model_id": model_id,
                    "implementation": "heuristic_v1",
                    "training_dataset_version": "0.0.1",
                    "params": {
                        "revenue_per_employee_floor": "50000",
                        "requested_to_revenue_ceiling": "0.18",
                    },
                },
            )
            v3_id = v3_resp.json()["version_id"]

            def _raise_loading_failed(**kwargs: object) -> object:
                from src.scoring.registry import ModelLoadingFailedError

                raise ModelLoadingFailedError("boom")

            monkeypatch.setattr("src.api.registry.verify_and_load_model_version", _raise_loading_failed)
            load_fail_resp = await client.post(
                "/api/v1/scoring/predictions",
                json={**spec_inputs, "model_version": v3_id},
            )
            assert load_fail_resp.status_code == 503
            assert load_fail_resp.json()["error_code"] == "MODEL_LOADING_FAILED"
            assert load_fail_resp.json()["retryable"] is True
            monkeypatch.undo()

            # Delete active deployment -> omitted model_version returns 503 MODEL_UNAVAILABLE.
            async with migrator_engine.begin() as conn:
                await conn.execute(sa.delete(ModelDeployment))

            no_dep_resp = await client.post("/api/v1/scoring/predictions", json=spec_inputs)
            assert no_dep_resp.status_code == 503
            assert no_dep_resp.json()["error_code"] == "MODEL_UNAVAILABLE"
            assert no_dep_resp.json()["retryable"] is True
        finally:
            await migrator_engine.dispose()

        async with app.state.db_engine.connect() as conn:
            subs = await conn.scalar(sa.select(sa.func.count()).select_from(ScoringSubmission))
            results = await conn.scalar(sa.select(sa.func.count()).select_from(ScoringResult))
            assert subs == 0
            assert results == 0
