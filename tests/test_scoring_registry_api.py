"""Integration tests for the Scoring API model registry endpoints."""

import hashlib
import json
import os
from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.app import create_app
from src.api.errors import ErrorCode
from src.api.registry import load_model_version
from src.common.settings import Settings
from src.db.deployments import active_deployment
from src.db.models import ModelDeployment, ModelVersion
from src.scoring.contracts import ModelInput
from src.scoring.heuristic import HeuristicRiskModel
from src.scoring.registry import (
    HEURISTIC_V1_CODE_VERSION,
    HEURISTIC_V1_QUALIFIED_NAME,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for disposable Scoring API integration tests",
)


def _isolated_settings(url: sa.URL, **overrides: object) -> Settings:
    """Construct Settings bound to an isolated disposable PostgreSQL database."""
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


@pytest.mark.anyio
async def test_models_crud_pagination_and_errors(
    isolated_postgres_database: sa.URL,
) -> None:
    """Create, list with cursor pagination, fetch by UUID, and reject bad requests."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Seeded model exists on initial list
        seeded_list = await client.get("/api/v1/scoring/models")
        assert seeded_list.status_code == 200
        seeded_body = seeded_list.json()
        assert len(seeded_body["items"]) == 1
        assert seeded_body["next_cursor"] is None
        seeded_model = seeded_body["items"][0]
        assert UUID(seeded_model["model_id"]).version == 7
        assert seeded_model["name"] == "Working capital risk"
        assert seeded_model["family"] == "heuristic"

        # Register two new models (name is trimmed)
        first = await client.post(
            "/api/v1/scoring/models",
            json={"name": "  Candidate A  ", "family": "heuristic"},
        )
        assert first.status_code == 201
        first_body = first.json()
        assert first_body["name"] == "Candidate A"
        assert first_body["family"] == "heuristic"
        assert UUID(first_body["model_id"]).version == 7
        assert datetime.fromisoformat(first_body["created_at"]).tzinfo is not None

        second = await client.post(
            "/api/v1/scoring/models",
            json={"name": "Candidate B", "family": "heuristic"},
        )
        assert second.status_code == 201
        second_body = second.json()
        assert UUID(second_body["model_id"]).version == 7

        # Duplicate name (including whitespace-trimmed duplicate) returns 409
        dup = await client.post(
            "/api/v1/scoring/models",
            json={"name": "Candidate A", "family": "heuristic"},
        )
        assert dup.status_code == 409
        assert dup.json()["error_code"] == "MODEL_ALREADY_EXISTS"

        dup_trimmed = await client.post(
            "/api/v1/scoring/models",
            json={"name": "  Candidate B  ", "family": "heuristic"},
        )
        assert dup_trimmed.status_code == 409
        assert dup_trimmed.json()["error_code"] == "MODEL_ALREADY_EXISTS"

        # Blank name, unknown family, extra fields rejected with 422 VALIDATION_ERROR
        for bad_payload in (
            {"name": "   ", "family": "heuristic"},
            {"name": "Valid", "family": "xgboost"},
            {"name": "Valid", "family": "heuristic", "extra": 1},
        ):
            bad_resp = await client.post("/api/v1/scoring/models", json=bad_payload)
            assert bad_resp.status_code == 422
            assert bad_resp.json()["error_code"] == "VALIDATION_ERROR"

        # Fetch by UUID and missing UUID
        fetched = await client.get(f"/api/v1/scoring/models/{first_body['model_id']}")
        assert fetched.status_code == 200
        assert fetched.json() == first_body

        missing = await client.get(f"/api/v1/scoring/models/{uuid4()}")
        assert missing.status_code == 404
        assert missing.json()["error_code"] == "MODEL_NOT_FOUND"

        # Cursor pagination across all 3 models with limit=2
        page1 = await client.get("/api/v1/scoring/models?limit=2")
        assert page1.status_code == 200
        p1 = page1.json()
        assert len(p1["items"]) == 2
        assert p1["next_cursor"] is not None

        page2 = await client.get(
            f"/api/v1/scoring/models?limit=2&cursor={p1['next_cursor']}"
        )
        assert page2.status_code == 200
        p2 = page2.json()
        assert len(p2["items"]) == 1
        assert p2["next_cursor"] is None

        all_ids = [item["model_id"] for item in p1["items"] + p2["items"]]
        assert len(set(all_ids)) == 3
        assert set(all_ids) == {
            seeded_model["model_id"],
            first_body["model_id"],
            second_body["model_id"],
        }

        # Malformed cursor rejected
        bad_cursor = await client.get("/api/v1/scoring/models?cursor=bad-token")
        assert bad_cursor.status_code == 422
        assert bad_cursor.json()["error_code"] == "VALIDATION_ERROR"
        assert bad_cursor.json()["details"][0]["field"] == "cursor"


@pytest.mark.anyio
async def test_model_versions_register_list_filter_detail_and_load(
    isolated_postgres_database: sa.URL,
) -> None:
    """Register versions preserving '0.20', never changing deployment, and round-trip load."""
    # Newer service build_version than the packaged implementation SHA must still load versions
    app = create_app(
        _isolated_settings(isolated_postgres_database, build_version="9.4.0")
    )
    seeded_version_id = "01a28607-4fe5-7155-bc94-3bc911114feb"

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Capture initial active deployment before registering anything
        async with app.state.db_engine.connect() as conn:
            initial_deployment_id, initial_active_version = await active_deployment(conn)
            initial_deployment_count = await conn.scalar(
                sa.select(sa.func.count()).select_from(ModelDeployment)
            )
            assert str(initial_active_version.version) == seeded_version_id

        # Fetch seeded model version and verify '0.20' preservation
        seeded_resp = await client.get(
            f"/api/v1/scoring/model-versions/{seeded_version_id}"
        )
        assert seeded_resp.status_code == 200
        seeded_ver = seeded_resp.json()
        assert seeded_ver["version_id"] == seeded_version_id
        assert seeded_ver["implementation"] == HEURISTIC_V1_QUALIFIED_NAME
        assert seeded_ver["code_version"] == HEURISTIC_V1_CODE_VERSION
        assert seeded_ver["training_dataset_version"] == "0.0.1"
        assert seeded_ver["params"] == {
            "revenue_per_employee_floor": "40000",
            "requested_to_revenue_ceiling": "0.20",
        }
        assert seeded_ver["artifact_format"] == "json"
        assert seeded_ver["artifact_uri"] is None
        expected_seed_hash = hashlib.sha256(
            b'{"requested_to_revenue_ceiling":"0.20","revenue_per_employee_floor":"40000"}'
        ).hexdigest()
        assert seeded_ver["artifact_hash"] == expected_seed_hash

        # Create a new model to register candidate versions under
        model_resp = await client.post(
            "/api/v1/scoring/models",
            json={"name": "Working capital risk candidate", "family": "heuristic"},
        )
        assert model_resp.status_code == 201
        candidate_model_id = model_resp.json()["model_id"]

        # Create an empty model (no versions) for filter empty-page check
        empty_model_resp = await client.post(
            "/api/v1/scoring/models",
            json={"name": "Empty candidate", "family": "heuristic"},
        )
        assert empty_model_resp.status_code == 201
        empty_model_id = empty_model_resp.json()["model_id"]

        # Register candidate version 1 with trailing zero '0.20'
        v1_resp = await client.post(
            "/api/v1/scoring/model-versions",
            json={
                "model_id": candidate_model_id,
                "implementation": "heuristic_v1",
                "training_dataset_version": " 0.0.1 ",
                "params": {
                    "revenue_per_employee_floor": "45000",
                    "requested_to_revenue_ceiling": "0.20",
                },
            },
        )
        assert v1_resp.status_code == 201
        v1 = v1_resp.json()
        assert UUID(v1["version_id"]).version == 7
        assert v1["model_id"] == candidate_model_id
        assert v1["implementation"] == HEURISTIC_V1_QUALIFIED_NAME
        assert v1["code_version"] == HEURISTIC_V1_CODE_VERSION
        assert v1["training_dataset_version"] == "0.0.1"
        assert v1["params"] == {
            "revenue_per_employee_floor": "45000",
            "requested_to_revenue_ceiling": "0.20",
        }
        assert v1["artifact_format"] == "json"
        assert v1["artifact_uri"] is None
        expected_v1_hash = hashlib.sha256(
            json.dumps(v1["params"], sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        assert v1["artifact_hash"] == expected_v1_hash
        assert datetime.fromisoformat(v1["created_at"]).tzinfo is not None

        # Register candidate version 2 (15% ceiling)
        v2_resp = await client.post(
            "/api/v1/scoring/model-versions",
            json={
                "model_id": candidate_model_id,
                "implementation": "heuristic_v1",
                "training_dataset_version": "0.0.2",
                "params": {
                    "revenue_per_employee_floor": "45000",
                    "requested_to_revenue_ceiling": "0.15",
                },
            },
        )
        assert v2_resp.status_code == 201
        v2 = v2_resp.json()

        # Verify model_deployments was untouched by registration
        async with app.state.db_engine.connect() as conn:
            current_deployment_id, current_active_version = await active_deployment(conn)
            current_deployment_count = await conn.scalar(
                sa.select(sa.func.count()).select_from(ModelDeployment)
            )
            assert current_deployment_id == initial_deployment_id
            assert current_active_version.version == initial_active_version.version
            assert current_deployment_count == initial_deployment_count

            # Round-trip load both seeded and newly registered versions via load_model_version
            loaded_seed = load_model_version(initial_active_version)
            assert isinstance(loaded_seed, HeuristicRiskModel)
            assert loaded_seed.params.requested_to_revenue_ceiling == Decimal("0.20")
            assert (
                loaded_seed.predict(
                    ModelInput(
                        annual_revenue=Decimal("1500000.00"),
                        employees=25,
                        requested_amount=Decimal("250000.00"),
                    )
                ).risk_label
                == "low_risk"
            )

            v2_row = (
                (
                    await conn.execute(
                        sa.select(ModelVersion.__table__).where(
                            ModelVersion.version == UUID(v2["version_id"])
                        )
                    )
                )
                .mappings()
                .one()
            )
            loaded_v2 = load_model_version(ModelVersion(**v2_row))
            assert isinstance(loaded_v2, HeuristicRiskModel)
            assert (
                loaded_v2.predict(
                    ModelInput(
                        annual_revenue=Decimal("1500000.00"),
                        employees=25,
                        requested_amount=Decimal("250000.00"),
                    )
                ).risk_label
                == "high_risk"
            )

        # Detail read for created version and unknown version
        v1_detail = await client.get(
            f"/api/v1/scoring/model-versions/{v1['version_id']}"
        )
        assert v1_detail.status_code == 200
        assert v1_detail.json() == v1

        missing_ver = await client.get(f"/api/v1/scoring/model-versions/{uuid4()}")
        assert missing_ver.status_code == 404
        assert missing_ver.json()["error_code"] == "MODEL_VERSION_NOT_FOUND"

        # List all versions with cursor pagination (3 versions total: seeded, v1, v2)
        p1_resp = await client.get("/api/v1/scoring/model-versions?limit=2")
        assert p1_resp.status_code == 200
        p1 = p1_resp.json()
        assert len(p1["items"]) == 2
        assert p1["next_cursor"] is not None

        p2_resp = await client.get(
            f"/api/v1/scoring/model-versions?limit=2&cursor={p1['next_cursor']}"
        )
        assert p2_resp.status_code == 200
        p2 = p2_resp.json()
        assert len(p2["items"]) == 1
        assert p2["next_cursor"] is None
        assert {item["version_id"] for item in p1["items"] + p2["items"]} == {
            seeded_version_id,
            v1["version_id"],
            v2["version_id"],
        }

        # Filter by model_id (candidate_model_id has 2; empty_model_id has 0)
        filtered = await client.get(
            f"/api/v1/scoring/model-versions?model_id={candidate_model_id}&limit=1"
        )
        assert filtered.status_code == 200
        f1 = filtered.json()
        assert len(f1["items"]) == 1
        assert f1["next_cursor"] is not None

        filtered2 = await client.get(
            f"/api/v1/scoring/model-versions?model_id={candidate_model_id}"
            f"&limit=1&cursor={f1['next_cursor']}"
        )
        assert filtered2.status_code == 200
        f2 = filtered2.json()
        assert len(f2["items"]) == 1
        assert f2["next_cursor"] is None
        assert {item["version_id"] for item in f1["items"] + f2["items"]} == {
            v1["version_id"],
            v2["version_id"],
        }

        empty_filtered = await client.get(
            f"/api/v1/scoring/model-versions?model_id={empty_model_id}"
        )
        assert empty_filtered.status_code == 200
        assert empty_filtered.json() == {"items": [], "next_cursor": None}


@pytest.mark.anyio
async def test_model_version_registration_and_load_error_cases(
    isolated_postgres_database: sa.URL,
) -> None:
    """Reject unsupported implementations, invalid params, unknown models, and tampered rows."""
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        model_resp = await client.post(
            "/api/v1/scoring/models",
            json={"name": "Validation check model", "family": "heuristic"},
        )
        assert model_resp.status_code == 201
        model_id = model_resp.json()["model_id"]

        # Unsupported implementation / arbitrary import path -> 422 UNSUPPORTED_MODEL_IMPLEMENTATION
        for bad_impl in (
            "unknown_impl",
            "src.scoring.heuristic.HeuristicRiskModel",
            "os.system",
        ):
            resp = await client.post(
                "/api/v1/scoring/model-versions",
                json={
                    "model_id": model_id,
                    "implementation": bad_impl,
                    "training_dataset_version": "0.0.1",
                    "params": {
                        "revenue_per_employee_floor": "40000",
                        "requested_to_revenue_ceiling": "0.20",
                    },
                },
            )
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "UNSUPPORTED_MODEL_IMPLEMENTATION"

        # Invalid params -> 422 INVALID_MODEL_PARAMETERS
        for bad_params in (
            {"revenue_per_employee_floor": "0", "requested_to_revenue_ceiling": "0.20"},
            {"revenue_per_employee_floor": "40000"},
            {
                "revenue_per_employee_floor": "40000",
                "requested_to_revenue_ceiling": "0.20",
                "extra": "bad",
            },
        ):
            resp = await client.post(
                "/api/v1/scoring/model-versions",
                json={
                    "model_id": model_id,
                    "implementation": "heuristic_v1",
                    "training_dataset_version": "0.0.1",
                    "params": bad_params,
                },
            )
            assert resp.status_code == 422
            body = resp.json()
            assert body["error_code"] == "INVALID_MODEL_PARAMETERS"
            assert body["details"]

        # Blank training_dataset_version and extra top-level fields -> 422 VALIDATION_ERROR
        for bad_req in (
            {
                "model_id": model_id,
                "implementation": "heuristic_v1",
                "training_dataset_version": "   ",
                "params": {
                    "revenue_per_employee_floor": "40000",
                    "requested_to_revenue_ceiling": "0.20",
                },
            },
            {
                "model_id": model_id,
                "implementation": "heuristic_v1",
                "training_dataset_version": "0.0.1",
                "params": {
                    "revenue_per_employee_floor": "40000",
                    "requested_to_revenue_ceiling": "0.20",
                },
                "code_version": "override",
            },
        ):
            resp = await client.post("/api/v1/scoring/model-versions", json=bad_req)
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "VALIDATION_ERROR"

        # Unknown model_id -> 404 MODEL_NOT_FOUND
        unknown_model = await client.post(
            "/api/v1/scoring/model-versions",
            json={
                "model_id": str(uuid4()),
                "implementation": "heuristic_v1",
                "training_dataset_version": "0.0.1",
                "params": {
                    "revenue_per_employee_floor": "40000",
                    "requested_to_revenue_ceiling": "0.20",
                },
            },
        )
        assert unknown_model.status_code == 404
        assert unknown_model.json()["error_code"] == "MODEL_NOT_FOUND"

    # Verify load_model_version maps stored incompatibility and digest failures to ApiError
    engine = create_async_engine(isolated_postgres_database)
    try:
        async with engine.connect() as conn:
            _, seeded = await active_deployment(conn)
    finally:
        await engine.dispose()

    bad_sha = ModelVersion(
        model_id=seeded.model_id,
        version=seeded.version,
        implementation=seeded.implementation,
        code_version="deadbeef" * 5,
        params=seeded.params,
        artifact_uri=seeded.artifact_uri,
        artifact_hash=seeded.artifact_hash,
        artifact_format=seeded.artifact_format,
        training_dataset_version=seeded.training_dataset_version,
    )
    with pytest.raises(Exception) as sha_exc:
        load_model_version(bad_sha)
    assert sha_exc.value.code is ErrorCode.INCOMPATIBLE_MODEL_IMPLEMENTATION

    rewritten_decimal = ModelVersion(
        model_id=seeded.model_id,
        version=seeded.version,
        implementation=seeded.implementation,
        code_version=seeded.code_version,
        params={
            "revenue_per_employee_floor": "40000",
            "requested_to_revenue_ceiling": "0.2",
        },
        artifact_uri=seeded.artifact_uri,
        artifact_hash=seeded.artifact_hash,
        artifact_format=seeded.artifact_format,
        training_dataset_version=seeded.training_dataset_version,
    )
    with pytest.raises(Exception) as digest_exc:
        load_model_version(rewritten_decimal)
    assert digest_exc.value.code is ErrorCode.MODEL_INTEGRITY_CHECK_FAILED


@pytest.mark.anyio
async def test_registry_maps_pool_statement_and_transient_db_errors_to_503(
    isolated_postgres_database: sa.URL,
) -> None:
    """Map pool timeouts, InterfaceError, and transient DBAPIError SQLSTATEs to 503."""
    from sqlalchemy.exc import DBAPIError, InterfaceError

    app = create_app(
        _isolated_settings(
            isolated_postgres_database,
            db_pool_size=1,
            db_max_overflow=0,
            db_pool_timeout=0.05,
        )
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        seeded_model_id = (await client.get("/api/v1/scoring/models")).json()["items"][0][
            "model_id"
        ]

        # 1. Real SQLAlchemy pool TimeoutError while the single pool connection is held.
        async with app.state.db_engine.connect():
            for method, url, kwargs in (
                ("GET", "/api/v1/scoring/models", {}),
                (
                    "POST",
                    "/api/v1/scoring/models",
                    {"json": {"name": "Pool Timeout Model", "family": "heuristic"}},
                ),
                ("GET", f"/api/v1/scoring/models/{seeded_model_id}", {}),
                (
                    "POST",
                    "/api/v1/scoring/model-versions",
                    {
                        "json": {
                            "model_id": seeded_model_id,
                            "implementation": "heuristic_v1",
                            "training_dataset_version": "0.0.1",
                            "params": {
                                "revenue_per_employee_floor": "40000",
                                "requested_to_revenue_ceiling": "0.20",
                            },
                        }
                    },
                ),
                ("GET", "/api/v1/scoring/model-versions", {}),
                ("GET", f"/api/v1/scoring/model-versions/{uuid4()}", {}),
            ):
                resp = await client.request(method, url, **kwargs)
                assert resp.status_code == 503
                assert resp.json()["error_code"] == "DATABASE_UNAVAILABLE"
                assert resp.json()["retryable"] is True

        # 2. InterfaceError and transient DBAPIError SQLSTATEs (including 57014 statement timeout).
        class _SqlstateOrig(Exception):
            def __init__(self, sqlstate: str) -> None:
                self.sqlstate = sqlstate
                super().__init__(f"sqlstate={sqlstate}")

        class _FailingEngine:
            def __init__(self, exc: Exception) -> None:
                self._exc = exc

            def connect(self) -> object:
                raise self._exc

            def begin(self) -> object:
                raise self._exc

        orig_engine = app.state.db_engine
        try:
            for transient_exc in (
                InterfaceError("SELECT 1", {}, Exception("connection closed")),
                DBAPIError("SELECT 1", {}, _SqlstateOrig("57014")),
                DBAPIError("SELECT 1", {}, _SqlstateOrig("08006")),
                DBAPIError("SELECT 1", {}, _SqlstateOrig("53300")),
            ):
                app.state.db_engine = _FailingEngine(transient_exc)
                for method, url, kwargs in (
                    ("GET", "/api/v1/scoring/models", {}),
                    (
                        "POST",
                        "/api/v1/scoring/models",
                        {"json": {"name": "Transient DB Model", "family": "heuristic"}},
                    ),
                    ("GET", f"/api/v1/scoring/models/{seeded_model_id}", {}),
                    (
                        "POST",
                        "/api/v1/scoring/model-versions",
                        {
                            "json": {
                                "model_id": seeded_model_id,
                                "implementation": "heuristic_v1",
                                "training_dataset_version": "0.0.1",
                                "params": {
                                    "revenue_per_employee_floor": "40000",
                                    "requested_to_revenue_ceiling": "0.20",
                                },
                            }
                        },
                    ),
                    ("GET", "/api/v1/scoring/model-versions", {}),
                    ("GET", f"/api/v1/scoring/model-versions/{uuid4()}", {}),
                ):
                    resp = await client.request(method, url, **kwargs)
                    assert resp.status_code == 503
                    assert resp.json()["error_code"] == "DATABASE_UNAVAILABLE"

            # Non-transient DBAPIError still maps to 500 INTERNAL_ERROR.
            app.state.db_engine = _FailingEngine(
                DBAPIError("SELECT 1", {}, _SqlstateOrig("42P01"))
            )
            non_transient_resp = await client.get("/api/v1/scoring/models")
            assert non_transient_resp.status_code == 500
            assert non_transient_resp.json()["error_code"] == "INTERNAL_ERROR"
        finally:
            app.state.db_engine = orig_engine
