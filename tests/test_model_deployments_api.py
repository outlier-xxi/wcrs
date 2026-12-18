"""Integration tests for model deployments, LRU cache resolution, and readiness recovery."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.app import create_app
from src.api.deployments import (
    _DEPLOYMENT_ADVISORY_LOCK_KEY,
    PinnedDeployment,
    resolve_active_deployment,
)
from src.api.errors import ApiError, ErrorCode
from src.common.settings import Settings
from src.db.deployments import (
    ActiveDeploymentRecord,
    active_deployment,
    get_active_deployment,
)
from src.db.models import Model, ModelDeployment, ModelVersion
from src.scoring.cache import ModelVersionCache
from src.scoring.contracts import ModelInput, ModelOutput
from tests.conftest import PostgresTestSettings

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
async def test_resolve_active_deployment_queries_db_caches_and_pins(
    isolated_postgres_database: sa.URL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Always query PostgreSQL first, cache verified versions, and pin selection."""
    engine = create_async_engine(isolated_postgres_database)
    cache = ModelVersionCache(maxsize=5)
    try:
        async with engine.connect() as conn:
            dep_id, dep_version = await active_deployment(conn)
            record = await get_active_deployment(conn)
            assert isinstance(record, ActiveDeploymentRecord)
            assert record.deployment_id == dep_id
            assert record.deployment_uuid.version == 7
            assert record.version.version == dep_version.version

            pinned1 = await resolve_active_deployment(conn, cache)
            assert isinstance(pinned1, PinnedDeployment)
            assert pinned1.deployment_internal_id == record.deployment_id
            assert pinned1.deployment_uuid == record.deployment_uuid
            assert pinned1.version_uuid == record.version.version
            assert record.version.version in cache

        # Second resolution hits cache without calling verify_and_load_model_version again
        def fail_if_called(**kwargs: object) -> object:
            raise AssertionError("Expected cache hit without reloading model")

        monkeypatch.setattr("src.api.registry.verify_and_load_model_version", fail_if_called)
        async with engine.connect() as conn:
            pinned2 = await resolve_active_deployment(conn, cache)
            assert pinned2.model is pinned1.model
            assert pinned2.deployment_uuid == pinned1.deployment_uuid

        # Database outage must NOT fall back to the warm cache
        class FailingConnection:
            async def execute(self, *args: object, **kwargs: object) -> object:
                raise OperationalError("SELECT 1", {}, Exception("db down"))

        with pytest.raises(ApiError) as outage_exc:
            await resolve_active_deployment(
                FailingConnection(),  # type: ignore[arg-type]
                cache,
            )
        assert outage_exc.value.code is ErrorCode.DATABASE_UNAVAILABLE
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_deployment_reads_pagination_filters_and_empty_state(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: PostgresTestSettings,
) -> None:
    """List deployments with cursor pagination/filters, fetch detail and active."""
    app = create_app(_isolated_settings(isolated_postgres_database))
    seeded_version_id = "01a28607-4fe5-7155-bc94-3bc911114feb"

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Active deployment returns the seeded deployment
        active_resp = await client.get("/api/v1/scoring/model-deployments/active")
        assert active_resp.status_code == 200
        seeded_dep = active_resp.json()
        assert UUID(seeded_dep["deployment_id"]).version == 7
        assert seeded_dep["model_version"] == seeded_version_id
        assert UUID(seeded_dep["model_id"]).version == 7
        seeded_ts = datetime.fromisoformat(seeded_dep["deployed_at"])
        assert seeded_ts.tzinfo is not None

        # Detail endpoint returns the exact deployment and 404 on unknown UUID
        detail_resp = await client.get(
            f"/api/v1/scoring/model-deployments/{seeded_dep['deployment_id']}"
        )
        assert detail_resp.status_code == 200
        assert detail_resp.json() == seeded_dep

        missing_resp = await client.get(
            f"/api/v1/scoring/model-deployments/{uuid4()}"
        )
        assert missing_resp.status_code == 404
        assert missing_resp.json()["error_code"] == "MODEL_DEPLOYMENT_NOT_FOUND"

        # Register another version and insert two additional deployments with distinct timestamps
        models_resp = await client.get("/api/v1/scoring/models")
        model_id = models_resp.json()["items"][0]["model_id"]
        v2_resp = await client.post(
            "/api/v1/scoring/model-versions",
            json={
                "model_id": model_id,
                "implementation": "heuristic_v1",
                "training_dataset_version": "0.0.2",
                "params": {
                    "revenue_per_employee_floor": "45000",
                    "requested_to_revenue_ceiling": "0.15",
                },
            },
        )
        assert v2_resp.status_code == 201
        v2_id = v2_resp.json()["version_id"]

        t1 = seeded_ts + timedelta(seconds=10)
        t2 = seeded_ts + timedelta(seconds=20)
        async with app.state.db_engine.begin() as conn:
            v2_internal_id = await conn.scalar(
                sa.select(ModelVersion.id).where(ModelVersion.version == UUID(v2_id))
            )
            seed_internal_id = await conn.scalar(
                sa.select(ModelVersion.id).where(
                    ModelVersion.version == UUID(seeded_version_id)
                )
            )
            dep1 = (
                await conn.execute(
                    sa.insert(ModelDeployment)
                    .values(model_version_id=v2_internal_id, deployed_at=t1)
                    .returning(ModelDeployment.uuid)
                )
            ).scalar_one()
            dep2 = (
                await conn.execute(
                    sa.insert(ModelDeployment)
                    .values(model_version_id=seed_internal_id, deployed_at=t2)
                    .returning(ModelDeployment.uuid)
                )
            ).scalar_one()

        # Active endpoint now reflects dep2
        active_after = await client.get("/api/v1/scoring/model-deployments/active")
        assert active_after.status_code == 200
        assert active_after.json()["deployment_id"] == str(dep2)
        assert active_after.json()["model_version"] == seeded_version_id

        # Cursor pagination across 3 deployments (newest first)
        p1 = await client.get("/api/v1/scoring/model-deployments?limit=2")
        assert p1.status_code == 200
        p1_body = p1.json()
        assert len(p1_body["items"]) == 2
        assert [i["deployment_id"] for i in p1_body["items"]] == [str(dep2), str(dep1)]
        assert p1_body["next_cursor"] is not None

        p2 = await client.get(
            f"/api/v1/scoring/model-deployments?limit=2&cursor={p1_body['next_cursor']}"
        )
        assert p2.status_code == 200
        p2_body = p2.json()
        assert [i["deployment_id"] for i in p2_body["items"]] == [
            seeded_dep["deployment_id"]
        ]
        assert p2_body["next_cursor"] is None

        # Filter by model_version
        by_v2 = await client.get(
            f"/api/v1/scoring/model-deployments?model_version={v2_id}"
        )
        assert by_v2.status_code == 200
        assert [i["deployment_id"] for i in by_v2.json()["items"]] == [str(dep1)]

        # Filter by deployed_from / deployed_to
        date_filtered = await client.get(
            "/api/v1/scoring/model-deployments",
            params={
                "deployed_from": t1.astimezone(UTC).isoformat(),
                "deployed_to": t1.astimezone(UTC).isoformat(),
            },
        )
        assert date_filtered.status_code == 200
        assert [i["deployment_id"] for i in date_filtered.json()["items"]] == [
            str(dep1)
        ]

        # Naive datetime, inverted range, and empty filter results
        for param_name in ("deployed_from", "deployed_to"):
            naive_resp = await client.get(
                f"/api/v1/scoring/model-deployments?{param_name}=2026-06-01T10:00:00"
            )
            assert naive_resp.status_code == 422
            assert naive_resp.json()["error_code"] == "VALIDATION_ERROR"

        inverted_range = await client.get(
            "/api/v1/scoring/model-deployments",
            params={
                "deployed_from": "2026-06-02T00:00:00Z",
                "deployed_to": "2026-06-01T00:00:00Z",
            },
        )
        assert inverted_range.status_code == 422
        assert inverted_range.json()["error_code"] == "VALIDATION_ERROR"
        assert inverted_range.json()["details"] == [
            {
                "field": "deployed_from",
                "code": "INVALID_RANGE",
                "message": "deployed_from must be less than or equal to deployed_to.",
            }
        ]

        empty_resp = await client.get(
            f"/api/v1/scoring/model-deployments?model_version={uuid4()}"
        )
        assert empty_resp.status_code == 200
        assert empty_resp.json() == {"items": [], "next_cursor": None}

        # Truncate model_deployments via migrator role -> active returns 503 MODEL_UNAVAILABLE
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

        no_active = await client.get("/api/v1/scoring/model-deployments/active")
        assert no_active.status_code == 503
        assert no_active.json()["error_code"] == "MODEL_UNAVAILABLE"


@pytest.mark.anyio
async def test_deploy_initial_rejects_bad_candidates_and_rolls_back(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: PostgresTestSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test initial null expectation, failed checks, activation, and rollback."""
    settings = _isolated_settings(isolated_postgres_database)
    app = create_app(settings)
    seeded_version_id = "01a28607-4fe5-7155-bc94-3bc911114feb"

    # Delete seeded deployment so we can verify initial activation with explicit null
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

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Missing expected_active_deployment_id -> 422 VALIDATION_ERROR
        missing_expectation = await client.post(
            "/api/v1/scoring/model-deployments",
            json={"model_version": seeded_version_id},
        )
        assert missing_expectation.status_code == 422
        assert missing_expectation.json()["error_code"] == "VALIDATION_ERROR"

        # Non-null expectation when no deployment exists -> 409 ACTIVE_DEPLOYMENT_CHANGED
        wrong_initial = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": seeded_version_id,
                "expected_active_deployment_id": str(uuid4()),
            },
        )
        assert wrong_initial.status_code == 409
        assert wrong_initial.json()["error_code"] == "ACTIVE_DEPLOYMENT_CHANGED"

        # Unknown model_version -> 404 MODEL_VERSION_NOT_FOUND
        unknown_ver = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": str(uuid4()),
                "expected_active_deployment_id": None,
            },
        )
        assert unknown_ver.status_code == 404
        assert unknown_ver.json()["error_code"] == "MODEL_VERSION_NOT_FOUND"

        # Initial activation with explicit null -> 201
        initial_resp = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": seeded_version_id,
                "expected_active_deployment_id": None,
            },
        )
        assert initial_resp.status_code == 201
        initial_dep = initial_resp.json()
        assert UUID(initial_dep["deployment_id"]).version == 7
        assert initial_dep["model_version"] == seeded_version_id

        # Subsequent explicit null expectation is rejected with 409
        second_null = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": seeded_version_id,
                "expected_active_deployment_id": None,
            },
        )
        assert second_null.status_code == 409
        assert second_null.json()["error_code"] == "ACTIVE_DEPLOYMENT_CHANGED"

        # Register candidate v2 (15% ceiling) and corrupted versions in DB
        models_resp = await client.get("/api/v1/scoring/models")
        model_id = models_resp.json()["items"][0]["model_id"]
        v2_resp = await client.post(
            "/api/v1/scoring/model-versions",
            json={
                "model_id": model_id,
                "implementation": "heuristic_v1",
                "training_dataset_version": "0.0.2",
                "params": {
                    "revenue_per_employee_floor": "45000",
                    "requested_to_revenue_ceiling": "0.15",
                },
            },
        )
        assert v2_resp.status_code == 201
        v2_id = v2_resp.json()["version_id"]

        async with app.state.db_engine.begin() as conn:
            internal_model_id = await conn.scalar(
                sa.select(Model.id).where(Model.uuid == UUID(model_id))
            )
            bad_impl_ver = (
                await conn.execute(
                    sa.insert(ModelVersion)
                    .values(
                        model_id=internal_model_id,
                        implementation="src.scoring.future.UnknownModel",
                        code_version="0" * 40,
                        params={
                            "revenue_per_employee_floor": "40000",
                            "requested_to_revenue_ceiling": "0.20",
                        },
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
                        model_id=internal_model_id,
                        implementation="src.scoring.heuristic.HeuristicRiskModel",
                        code_version="b096312b22570259027a8ee147d312bffec8d7ca",
                        params={
                            "revenue_per_employee_floor": "40000",
                            "requested_to_revenue_ceiling": "0.20",
                        },
                        artifact_uri=None,
                        artifact_hash=b"\x00" * 32,
                        artifact_format="json",
                        training_dataset_version="0.0.1",
                    )
                    .returning(ModelVersion.version)
                )
            ).scalar_one()

        for bad_ver, expected_code in (
            (bad_impl_ver, "INCOMPATIBLE_MODEL_IMPLEMENTATION"),
            (bad_hash_ver, "MODEL_INTEGRITY_CHECK_FAILED"),
        ):
            failed = await client.post(
                "/api/v1/scoring/model-deployments",
                json={
                    "model_version": str(bad_ver),
                    "expected_active_deployment_id": initial_dep["deployment_id"],
                },
            )
            assert failed.status_code == 422
            assert failed.json()["error_code"] == expected_code

        # Smoke test failure rejects candidate without changing Active model
        class BrokenSmokeModel:
            def predict(self, features: ModelInput) -> ModelOutput:
                raise RuntimeError("smoke failure")

        monkeypatch.setattr(
            "src.api.deployments.load_model_version",
            lambda version: BrokenSmokeModel(),
        )
        smoke_fail = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": v2_id,
                "expected_active_deployment_id": initial_dep["deployment_id"],
            },
        )
        assert smoke_fail.status_code == 422
        assert smoke_fail.json()["error_code"] == "MODEL_SMOKE_TEST_FAILED"
        monkeypatch.undo()

        # Active model remained initial_dep throughout all failures
        still_active = await client.get("/api/v1/scoring/model-deployments/active")
        assert still_active.json()["deployment_id"] == initial_dep["deployment_id"]

        # Activate v2
        v2_dep_resp = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": v2_id,
                "expected_active_deployment_id": initial_dep["deployment_id"],
            },
        )
        assert v2_dep_resp.status_code == 201
        v2_dep = v2_dep_resp.json()
        assert v2_dep["model_version"] == v2_id
        assert v2_dep["deployment_id"] != initial_dep["deployment_id"]

        # Rollback to seeded_version_id appends a new deployment and reuses cache
        rollback_resp = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": seeded_version_id,
                "expected_active_deployment_id": v2_dep["deployment_id"],
            },
        )
        assert rollback_resp.status_code == 201
        rb_dep = rollback_resp.json()
        assert rb_dep["model_version"] == seeded_version_id
        assert rb_dep["deployment_id"] not in {
            initial_dep["deployment_id"],
            v2_dep["deployment_id"],
        }

        history = await client.get("/api/v1/scoring/model-deployments")
        assert [i["deployment_id"] for i in history.json()["items"]] == [
            rb_dep["deployment_id"],
            v2_dep["deployment_id"],
            initial_dep["deployment_id"],
        ]


@pytest.mark.anyio
async def test_concurrent_deployers_advisory_lock_race_and_timestamp_under_lock(
    isolated_postgres_database: sa.URL,
) -> None:
    """Race two independent deployers against one expectation: one 201, one 409."""
    settings = _isolated_settings(isolated_postgres_database)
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
        active = (await client_a.get("/api/v1/scoring/model-deployments/active")).json()
        model_id = active["model_id"]

        v2 = (
            await client_a.post(
                "/api/v1/scoring/model-versions",
                json={
                    "model_id": model_id,
                    "implementation": "heuristic_v1",
                    "training_dataset_version": "0.0.2",
                    "params": {
                        "revenue_per_employee_floor": "45000",
                        "requested_to_revenue_ceiling": "0.15",
                    },
                },
            )
        ).json()
        v3 = (
            await client_a.post(
                "/api/v1/scoring/model-versions",
                json={
                    "model_id": model_id,
                    "implementation": "heuristic_v1",
                    "training_dataset_version": "0.0.3",
                    "params": {
                        "revenue_per_employee_floor": "50000",
                        "requested_to_revenue_ceiling": "0.10",
                    },
                },
            )
        ).json()

        # Concurrent race against the same expected_active_deployment_id
        resp_a, resp_b = await asyncio.gather(
            client_a.post(
                "/api/v1/scoring/model-deployments",
                json={
                    "model_version": v2["version_id"],
                    "expected_active_deployment_id": active["deployment_id"],
                },
            ),
            client_b.post(
                "/api/v1/scoring/model-deployments",
                json={
                    "model_version": v3["version_id"],
                    "expected_active_deployment_id": active["deployment_id"],
                },
            ),
        )
        statuses = sorted([resp_a.status_code, resp_b.status_code])
        assert statuses == [201, 409]
        winner = resp_a if resp_a.status_code == 201 else resp_b
        loser = resp_b if resp_a.status_code == 201 else resp_a
        assert loser.json()["error_code"] == "ACTIVE_DEPLOYMENT_CHANGED"

        current_active = (
            await client_b.get("/api/v1/scoring/model-deployments/active")
        ).json()
        assert current_active == winner.json()

        # Verify pg_advisory_xact_lock blocks a deployer and deployed_at is assigned under lock
        async with replica_a.state.db_engine.begin() as holder:
            holder_pid = await holder.scalar(sa.select(sa.func.pg_backend_pid()))
            await holder.execute(
                sa.select(sa.func.pg_advisory_xact_lock(_DEPLOYMENT_ADVISORY_LOCK_KEY))
            )

            blocked_deploy = asyncio.create_task(
                client_b.post(
                    "/api/v1/scoring/model-deployments",
                    json={
                        "model_version": v3["version_id"],
                        "expected_active_deployment_id": current_active["deployment_id"],
                    },
                )
            )
            # Wait until PostgreSQL reports blocked_deploy is waiting on holder_pid
            pg_stat = sa.table("pg_stat_activity", sa.column("pid"))
            blocking_query = sa.select(pg_stat.c.pid).where(
                sa.literal(holder_pid) == sa.any_(sa.func.pg_blocking_pids(pg_stat.c.pid))
            )
            async with replica_b.state.db_engine.connect() as observer:
                for _ in range(100):
                    waiting = (await observer.execute(blocking_query)).all()
                    if waiting:
                        break
                    await asyncio.sleep(0.02)
                else:
                    pytest.fail("Concurrent deployer did not block on advisory lock")

            # Record time right before releasing the holder transaction
            release_time = await holder.scalar(sa.select(sa.func.clock_timestamp()))

        deploy_resp = await blocked_deploy
        assert deploy_resp.status_code == 201
        deployed_at = datetime.fromisoformat(deploy_resp.json()["deployed_at"])
        assert deployed_at >= release_time


@pytest.mark.anyio
async def test_two_replicas_lru_eviction_and_inflight_pinning(
    isolated_postgres_database: sa.URL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two replicas observe switches, evict LRU above 5 versions, and pin in-flight work."""
    settings = _isolated_settings(isolated_postgres_database)
    replica_a = create_app(settings)
    replica_b = create_app(settings)

    async with (
        replica_a.router.lifespan_context(replica_a),
        replica_b.router.lifespan_context(replica_b),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=replica_a),
            base_url="http://replica-a",
        ) as client_a,
    ):
        active = (await client_a.get("/api/v1/scoring/model-deployments/active")).json()
        model_id = active["model_id"]
        current_dep_id = active["deployment_id"]

        # Start an in-flight scoring operation on replica_b pinned to seeded version (20% ceiling)
        async with replica_b.state.db_engine.connect() as conn:
            inflight_pinned = await resolve_active_deployment(
                conn, replica_b.state.model_cache
            )
        assert str(inflight_pinned.version_uuid) == active["model_version"]

        # Register 5 new versions and activate each via replica_a, resolving on replica_b
        created_versions: list[str] = []
        for idx in range(5):
            ceiling = f"0.{11 + idx}"
            ver = (
                await client_a.post(
                    "/api/v1/scoring/model-versions",
                    json={
                        "model_id": model_id,
                        "implementation": "heuristic_v1",
                        "training_dataset_version": f"0.0.{idx + 2}",
                        "params": {
                            "revenue_per_employee_floor": "40000",
                            "requested_to_revenue_ceiling": ceiling,
                        },
                    },
                )
            ).json()
            created_versions.append(ver["version_id"])
            dep = (
                await client_a.post(
                    "/api/v1/scoring/model-deployments",
                    json={
                        "model_version": ver["version_id"],
                        "expected_active_deployment_id": current_dep_id,
                    },
                )
            ).json()
            current_dep_id = dep["deployment_id"]

            # Replica B observes the switch on its next lookup
            async with replica_b.state.db_engine.connect() as conn:
                resolved_b = await resolve_active_deployment(
                    conn, replica_b.state.model_cache
                )
            assert str(resolved_b.version_uuid) == ver["version_id"]
            assert str(resolved_b.deployment_uuid) == current_dep_id

        # Seeded version was evicted from replica_b's 5-entry LRU cache
        assert len(replica_b.state.model_cache) == 5
        assert inflight_pinned.version_uuid not in replica_b.state.model_cache

        # In-flight pinned model still uses the original seeded deployment & 20% ceiling
        sample = ModelInput(
            annual_revenue=Decimal("1500000.00"),
            employees=25,
            requested_amount=Decimal("250000.00"),
        )
        assert inflight_pinned.model.predict(sample).risk_label == "low_risk"
        assert resolved_b.model.predict(sample).risk_label == "high_risk"

        # Rollback to created_versions[2] (still in replica_b's cache) -> new deployment, cache hit
        rb_dep = (
            await client_a.post(
                "/api/v1/scoring/model-deployments",
                json={
                    "model_version": created_versions[2],
                    "expected_active_deployment_id": current_dep_id,
                },
            )
        ).json()

        def fail_on_reload(**kwargs: object) -> object:
            raise AssertionError("Rollback to cached version should reuse LRU entry")

        monkeypatch.setattr("src.api.registry.verify_and_load_model_version", fail_on_reload)
        async with replica_b.state.db_engine.connect() as conn:
            rb_resolved = await resolve_active_deployment(
                conn, replica_b.state.model_cache
            )
        assert str(rb_resolved.deployment_uuid) == rb_dep["deployment_id"]
        assert str(rb_resolved.version_uuid) == created_versions[2]


@pytest.mark.anyio
async def test_startup_failure_readiness_and_background_recovery(
    isolated_postgres_database: sa.URL,
    postgres_test_settings: PostgresTestSettings,
) -> None:
    """Stay live, report 503 when unready, allow recovery routes, and recover in background."""
    # Remove deployments so startup finds no active deployment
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

    settings = _isolated_settings(
        isolated_postgres_database,
        model_recovery_interval=0.05,
    )
    app = create_app(settings)
    seeded_version_id = "01a28607-4fe5-7155-bc94-3bc911114feb"

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        assert app.state.model_ready is False
        assert (await client.get("/health/live")).status_code == 200
        ready_missing = await client.get("/health/ready")
        assert ready_missing.status_code == 503
        assert ready_missing.json() == {"status": "not_ready"}

        # Recovery routes remain accessible while unready: deploy a bad version directly in DB
        # first to verify corrupt active model also keeps /health/ready at 503
        async with app.state.db_engine.begin() as conn:
            model_pk = await conn.scalar(sa.select(Model.id).limit(1))
            seeded_pk = await conn.scalar(
                sa.select(ModelVersion.id).where(
                    ModelVersion.version == UUID(seeded_version_id)
                )
            )
            bad_ver_pk = (
                await conn.execute(
                    sa.insert(ModelVersion)
                    .values(
                        model_id=model_pk,
                        implementation="src.scoring.future.UnknownModel",
                        code_version="0" * 40,
                        params={
                            "revenue_per_employee_floor": "40000",
                            "requested_to_revenue_ceiling": "0.20",
                        },
                        artifact_uri=None,
                        artifact_hash=b"\x01" * 32,
                        artifact_format="json",
                        training_dataset_version="0.0.1",
                    )
                    .returning(ModelVersion.id)
                )
            ).scalar_one()
            bad_dep_uuid = (
                await conn.execute(
                    sa.insert(ModelDeployment)
                    .values(model_version_id=bad_ver_pk)
                    .returning(ModelDeployment.uuid)
                )
            ).scalar_one()

        assert (await client.get("/health/ready")).status_code == 503
        active_bad = await client.get("/api/v1/scoring/model-deployments/active")
        assert active_bad.status_code == 200
        assert active_bad.json()["deployment_id"] == str(bad_dep_uuid)

        # Background recovery task automatically warms cache and flips readiness once a valid
        # deployment is committed externally (without calling /health/ready first)
        async with app.state.db_engine.begin() as conn:
            await conn.execute(
                sa.insert(ModelDeployment).values(
                    model_version_id=seeded_pk,
                    deployed_at=sa.func.clock_timestamp(),
                )
            )

        for _ in range(50):
            if app.state.model_ready:
                break
            await asyncio.sleep(0.03)
        else:
            pytest.fail("Background recovery task did not recover readiness")

        assert UUID(seeded_version_id) in app.state.model_cache
        ready_ok = await client.get("/health/ready")
        assert ready_ok.status_code == 200
        assert ready_ok.json() == {"status": "ready"}

    # Background recovery task must be cleanly stopped after lifespan shutdown
    assert app.state.recovery_task.done()


@pytest.mark.anyio
async def test_startup_with_corrupt_active_model_allows_http_recovery(
    isolated_postgres_database: sa.URL,
) -> None:
    """Recover from a corrupt startup deployment using POST /model-deployments."""
    seeded_version_id = "01a28607-4fe5-7155-bc94-3bc911114feb"
    setup_engine = create_async_engine(isolated_postgres_database)
    try:
        async with setup_engine.begin() as conn:
            model_pk = await conn.scalar(sa.select(Model.id).limit(1))
            bad_ver_pk = (
                await conn.execute(
                    sa.insert(ModelVersion)
                    .values(
                        model_id=model_pk,
                        implementation="src.scoring.heuristic.HeuristicRiskModel",
                        code_version="b096312b22570259027a8ee147d312bffec8d7ca",
                        params={
                            "revenue_per_employee_floor": "40000",
                            "requested_to_revenue_ceiling": "0.20",
                        },
                        artifact_uri=None,
                        artifact_hash=b"\xff" * 32,
                        artifact_format="json",
                        training_dataset_version="0.0.1",
                    )
                    .returning(ModelVersion.id)
                )
            ).scalar_one()
            bad_dep_uuid = (
                await conn.execute(
                    sa.insert(ModelDeployment)
                    .values(
                        model_version_id=bad_ver_pk,
                        deployed_at=sa.func.clock_timestamp(),
                    )
                    .returning(ModelDeployment.uuid)
                )
            ).scalar_one()
    finally:
        await setup_engine.dispose()

    app = create_app(_isolated_settings(isolated_postgres_database))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        assert app.state.model_ready is False
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 503

        recover = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": seeded_version_id,
                "expected_active_deployment_id": str(bad_dep_uuid),
            },
        )
        assert recover.status_code == 201
        assert (await client.get("/health/ready")).status_code == 200


@pytest.mark.anyio
async def test_readiness_returns_503_on_db_outage_even_with_warm_cache(
    isolated_postgres_database: sa.URL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Warm cache must not mask a DB outage on /health/ready; recovers when DB returns."""
    app = create_app(_isolated_settings(isolated_postgres_database))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        assert app.state.model_ready is True
        assert (await client.get("/health/ready")).status_code == 200

        async def fail_active(conn: object) -> object:
            raise OperationalError("SELECT 1", {}, Exception("db outage"))

        monkeypatch.setattr("src.api.deployments.get_active_deployment", fail_active)
        assert (await client.get("/health/live")).status_code == 200
        ready_down = await client.get("/health/ready")
        assert ready_down.status_code == 503
        assert ready_down.json() == {"status": "not_ready"}
        assert app.state.model_ready is False

        monkeypatch.undo()
        ready_up = await client.get("/health/ready")
        assert ready_up.status_code == 200
        assert ready_up.json() == {"status": "ready"}
        assert app.state.model_ready is True

