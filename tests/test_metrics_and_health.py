"""Tests for Operational API Prometheus metrics and health probe contracts."""

import asyncio
import os
from uuid import UUID, uuid7

import httpx
import pytest
import sqlalchemy as sa
from fastapi import APIRouter
from prometheus_client import CONTENT_TYPE_LATEST
from prometheus_client.parser import text_string_to_metric_families
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.app import create_app
from src.api.deployments import PinnedDeployment
from src.common.settings import Settings
from src.db.models import Model, ModelDeployment, ModelVersion
from src.scoring.contracts import ModelInput, ModelOutput

_EXPECTED_HTTP_BUCKETS_SECONDS = [
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.075,
    0.1,
    0.15,
    0.25,
    0.5,
    0.75,
    1.0,
    1.5,
    2.0,
    3.0,
    5.0,
    float("inf"),
]
_EXPECTED_SCORING_BUCKETS_SECONDS = [
    1e-6,
    2.5e-6,
    5e-6,
    1e-5,
    2.5e-5,
    5e-5,
    1e-4,
    2.5e-4,
    5e-4,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.015,
    0.025,
    0.05,
    0.075,
    0.1,
    0.15,
    0.25,
    0.5,
    0.75,
    1.0,
    1.5,
    2.0,
    float("inf"),
]


def _test_settings(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> Settings:
    """Build isolated settings without reading the local .env file."""
    monkeypatch.setenv("DB_PASSWORD", "super-secret-password")
    return Settings(_env_file=None, **overrides)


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


def _parse_metrics(body: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    """Parse Prometheus text exposition into metric name -> [(labels, value)]."""
    parsed: dict[str, list[tuple[dict[str, str], float]]] = {}
    for family in text_string_to_metric_families(body):
        for sample in family.samples:
            parsed.setdefault(sample.name, []).append((dict(sample.labels), sample.value))
    return parsed


def _sample_value(
    metrics: dict[str, list[tuple[dict[str, str], float]]],
    name: str,
    **labels: str,
) -> float:
    """Return the sample value matching exact labels or 0.0 when absent."""
    for sample_labels, value in metrics.get(name, []):
        if sample_labels == labels:
            return value
    return 0.0


@pytest.mark.anyio
async def test_metrics_endpoint_http_instrumentation_isolation_and_buckets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expose isolated per-app /metrics with bounded HTTP labels, buckets, and in-flight gauge."""
    app_a = create_app(_test_settings(monkeypatch, db_port=1, db_pool_timeout=0.05))
    app_b = create_app(_test_settings(monkeypatch, db_port=1, db_pool_timeout=0.05))

    entered = asyncio.Event()
    release = asyncio.Event()
    slow_router = APIRouter()

    @slow_router.get("/_test/slow")
    async def slow_endpoint() -> dict[str, str]:
        entered.set()
        await release.wait()
        return {"status": "done"}

    app_a.include_router(slow_router)

    async with (
        app_a.router.lifespan_context(app_a),
        app_b.router.lifespan_context(app_b),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_a),
            base_url="http://testserver",
        ) as client_a,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_b),
            base_url="http://testserver",
        ) as client_b,
    ):
        assert (await client_a.get("/health/live")).status_code == 200
        assert (
            await client_a.get("/api/v1/business/companies/not-a-valid-uuid-999")
        ).status_code == 422
        assert (await client_a.get("/does/not/exist/secret-entity-123")).status_code == 404

        slow_task = asyncio.create_task(client_a.get("/_test/slow"))
        await entered.wait()

        inflight_scrape = await client_a.get("/metrics")
        assert inflight_scrape.status_code == 200
        assert inflight_scrape.headers["content-type"] == CONTENT_TYPE_LATEST

        inflight_metrics = _parse_metrics(inflight_scrape.text)
        assert "wcrs_inference_queue_duration_seconds" not in inflight_metrics
        assert "wcrs_inference_queue_duration_seconds_bucket" not in inflight_metrics
        assert (
            _sample_value(
                inflight_metrics,
                "wcrs_http_requests_in_progress",
                method="GET",
                route="/_test/slow",
            )
            == 1.0
        )

        release.set()
        assert (await slow_task).status_code == 200

        scrape_a = await client_a.get("/metrics")
        assert scrape_a.status_code == 200
        metrics_a = _parse_metrics(scrape_a.text)

        assert (
            _sample_value(
                metrics_a,
                "wcrs_http_requests_in_progress",
                method="GET",
                route="/_test/slow",
            )
            == 0.0
        )
        assert (
            _sample_value(
                metrics_a,
                "wcrs_http_requests_total",
                method="GET",
                route="/health/live",
                status_code="200",
            )
            == 1.0
        )
        assert (
            _sample_value(
                metrics_a,
                "wcrs_http_requests_total",
                method="GET",
                route="/api/v1/business/companies/{company_id}",
                status_code="422",
            )
            == 1.0
        )
        assert (
            _sample_value(
                metrics_a,
                "wcrs_http_requests_total",
                method="GET",
                route="unmatched",
                status_code="404",
            )
            == 1.0
        )
        assert (
            _sample_value(
                metrics_a,
                "wcrs_http_requests_total",
                method="GET",
                route="/_test/slow",
                status_code="200",
            )
            == 1.0
        )
        assert "not-a-valid-uuid-999" not in scrape_a.text
        assert "secret-entity-123" not in scrape_a.text

        health_buckets = [
            float(labels["le"])
            for labels, _ in metrics_a.get("wcrs_http_request_duration_seconds_bucket", [])
            if labels["method"] == "GET" and labels["route"] == "/health/live"
        ]
        assert health_buckets == _EXPECTED_HTTP_BUCKETS_SECONDS
        assert (
            _sample_value(
                metrics_a,
                "wcrs_http_request_duration_seconds_count",
                method="GET",
                route="/health/live",
            )
            == 1.0
        )

        # App B has an isolated CollectorRegistry with zero requests recorded for app A routes.
        scrape_b = await client_b.get("/metrics")
        assert scrape_b.status_code == 200
        metrics_b = _parse_metrics(scrape_b.text)
        assert (
            _sample_value(
                metrics_b,
                "wcrs_http_requests_total",
                method="GET",
                route="/health/live",
                status_code="200",
            )
            == 0.0
        )


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for disposable metrics and health integration tests",
)
@pytest.mark.anyio
async def test_active_model_gauge_lifecycle_deployment_rollback_and_outage(
    isolated_postgres_database: sa.URL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Export only the active deployment on wcrs_active_model_info and clear on unready."""
    seeded_version_id = "01a28607-4fe5-7155-bc94-3bc911114feb"
    app = create_app(_isolated_settings(isolated_postgres_database))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 200

        active1 = (await client.get("/api/v1/scoring/model-deployments/active")).json()
        dep1_id = active1["deployment_id"]
        model_id = active1["model_id"]

        scrape1 = _parse_metrics((await client.get("/metrics")).text)
        assert scrape1.get("wcrs_active_model_info") == [
            ({"model_version": seeded_version_id, "deployment_id": dep1_id}, 1.0)
        ]

        # Register v2 and deploy it -> gauge switches cleanly and retires dep1.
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

        dep2_resp = await client.post(
            "/api/v1/scoring/model-deployments",
            json={"model_version": v2_id, "expected_active_deployment_id": dep1_id},
        )
        assert dep2_resp.status_code == 201
        dep2_id = dep2_resp.json()["deployment_id"]

        scrape2 = _parse_metrics((await client.get("/metrics")).text)
        assert scrape2.get("wcrs_active_model_info") == [
            ({"model_version": v2_id, "deployment_id": dep2_id}, 1.0)
        ]

        # Rollback to seeded_version_id -> new dep3 exported, dep2 retired.
        dep3_resp = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": seeded_version_id,
                "expected_active_deployment_id": dep2_id,
            },
        )
        assert dep3_resp.status_code == 201
        dep3_id = dep3_resp.json()["deployment_id"]

        scrape3 = _parse_metrics((await client.get("/metrics")).text)
        assert scrape3.get("wcrs_active_model_info") == [
            ({"model_version": seeded_version_id, "deployment_id": dep3_id}, 1.0)
        ]

        # DB outage makes /health/ready return 503 and clears active model gauge,
        # while /health/live stays 200.
        async def fail_active(conn: object) -> object:
            raise OperationalError("SELECT 1", {}, Exception("db down"))

        monkeypatch.setattr("src.api.deployments.get_active_deployment", fail_active)
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 503
        scrape_down = _parse_metrics((await client.get("/metrics")).text)
        assert scrape_down.get("wcrs_active_model_info", []) == []

        # Recovery restores readiness and active model gauge.
        monkeypatch.undo()
        assert (await client.get("/health/ready")).status_code == 200
        scrape_recovered = _parse_metrics((await client.get("/metrics")).text)
        assert scrape_recovered.get("wcrs_active_model_info") == [
            ({"model_version": seeded_version_id, "deployment_id": dep3_id}, 1.0)
        ]


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for disposable metrics and health integration tests",
)
@pytest.mark.anyio
async def test_unready_startup_allows_recovery_and_updates_active_model_gauge(
    isolated_postgres_database: sa.URL,
) -> None:
    """Startup with corrupt model keeps recovery routes open and updates gauge on recovery."""
    seeded_version_id = "01a28607-4fe5-7155-bc94-3bc911114feb"
    setup_engine = create_async_engine(isolated_postgres_database)
    try:
        async with setup_engine.begin() as conn:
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

    app = create_app(
        _isolated_settings(isolated_postgres_database, model_recovery_interval=0.05)
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 503
        assert (
            _parse_metrics((await client.get("/metrics")).text).get(
                "wcrs_active_model_info", []
            )
            == []
        )

        # Recovery route remains accessible while unready.
        recover = await client.post(
            "/api/v1/scoring/model-deployments",
            json={
                "model_version": seeded_version_id,
                "expected_active_deployment_id": str(bad_dep_uuid),
            },
        )
        assert recover.status_code == 201
        recovered_dep_id = recover.json()["deployment_id"]
        assert (await client.get("/health/ready")).status_code == 200
        assert _parse_metrics((await client.get("/metrics")).text).get(
            "wcrs_active_model_info"
        ) == [
            (
                {
                    "model_version": seeded_version_id,
                    "deployment_id": recovered_dep_id,
                },
                1.0,
            )
        ]

        # Insert another bad deployment directly and wait for background recovery loop
        # after inserting a valid deployment.
        async with app.state.db_engine.begin() as conn:
            await conn.execute(
                sa.insert(ModelDeployment).values(
                    model_version_id=bad_ver_pk,
                    deployed_at=sa.func.clock_timestamp(),
                )
            )
        assert (await client.get("/health/ready")).status_code == 503
        assert (
            _parse_metrics((await client.get("/metrics")).text).get(
                "wcrs_active_model_info", []
            )
            == []
        )

        async with app.state.db_engine.begin() as conn:
            loop_dep_uuid = (
                await conn.execute(
                    sa.insert(ModelDeployment)
                    .values(
                        model_version_id=seeded_pk,
                        deployed_at=sa.func.clock_timestamp(),
                    )
                    .returning(ModelDeployment.uuid)
                )
            ).scalar_one()

        for _ in range(50):
            if app.state.model_ready:
                break
            await asyncio.sleep(0.03)
        else:
            pytest.fail("Background recovery loop did not restore readiness")

        assert _parse_metrics((await client.get("/metrics")).text).get(
            "wcrs_active_model_info"
        ) == [
            (
                {
                    "model_version": seeded_version_id,
                    "deployment_id": str(loop_dep_uuid),
                },
                1.0,
            )
        ]


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for disposable metrics and health integration tests",
)
@pytest.mark.anyio
async def test_raw_predictions_increment_only_raw_counter(
    isolated_postgres_database: sa.URL,
) -> None:
    """Measure raw predictions separately without touching live scoring or replay metrics."""
    app = create_app(_isolated_settings(isolated_postgres_database))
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
        assert (await client.post("/api/v1/scoring/predictions", json=valid_body)).status_code == 200
        assert (
            await client.post(
                "/api/v1/scoring/predictions",
                json={**valid_body, "model_version": str(uuid7())},
            )
        ).status_code == 404
        assert (
            await client.post(
                "/api/v1/scoring/predictions",
                json={**valid_body, "currency": "USD"},
            )
        ).status_code == 422
        assert (
            await client.post(
                "/api/v1/scoring/predictions",
                json={**valid_body, "annual_revenue": "0.00"},
            )
        ).status_code == 422

        metrics = _parse_metrics((await client.get("/metrics")).text)
        assert (
            _sample_value(metrics, "wcrs_raw_predictions_total", status="success") == 1.0
        )
        assert _sample_value(metrics, "wcrs_raw_predictions_total", status="error") == 3.0
        assert metrics.get("wcrs_scoring_attempts_total", []) == []
        assert metrics.get("wcrs_predictions_total", []) == []
        assert metrics.get("wcrs_scoring_errors_total", []) == []
        assert metrics.get("wcrs_scoring_duration_seconds_count", []) == []
        assert metrics.get("wcrs_idempotency_replays_total", []) == []


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for disposable metrics and health integration tests",
)
@pytest.mark.anyio
async def test_live_scoring_replays_errors_buckets_and_bounded_labels(
    isolated_postgres_database: sa.URL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Export live scoring attempts, predictions, errors, replays, and bounded labels."""
    app = create_app(_isolated_settings(isolated_postgres_database))
    sensitive_values: set[str] = set()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Register healthy company + snapshot and zero-revenue company + snapshot.
        c1 = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "B12345678",
                "name": "Healthy Metrics SL",
                "incorporation_date": "2018-05-01",
                "ine_community_code": "13",
                "nace_code": "K",
            },
        )
        assert c1.status_code == 201
        c1_id = c1.json()["company_id"]
        sensitive_values.update({c1_id, "B12345678", c1.headers["X-Request-ID"]})

        s1 = await client.post(
            f"/api/v1/business/companies/{c1_id}/details",
            json={
                "effective_at": "2026-01-01T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "annual_ebitda": "200000.00",
                "currency": "EUR",
            },
        )
        assert s1.status_code == 201
        sensitive_values.add(s1.json()["snapshot_id"])

        c2 = await client.post(
            "/api/v1/business/companies",
            json={
                "tax_id": "B87654321",
                "name": "Zero Revenue SL",
                "incorporation_date": "2019-01-01",
                "ine_community_code": "13",
                "nace_code": "K",
            },
        )
        assert c2.status_code == 201
        c2_id = c2.json()["company_id"]
        sensitive_values.update({c2_id, "B87654321", c2.headers["X-Request-ID"]})

        s2 = await client.post(
            f"/api/v1/business/companies/{c2_id}/details",
            json={
                "effective_at": "2026-01-01T00:00:00Z",
                "employees": 10,
                "annual_revenue": "0.00",
                "currency": "EUR",
            },
        )
        assert s2.status_code == 201
        sensitive_values.add(s2.json()["snapshot_id"])

        # 1. Live low_risk scoring (legacy_crm).
        key1 = str(uuid7())
        payload1 = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-METRIC-1",
            "company_id": c1_id,
            "requested_amount": "120000.00",
            "currency": "EUR",
            "fast_review_required": False,
            "referred_by_partner_channel": False,
        }
        r1 = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key1},
            json=payload1,
        )
        assert r1.status_code == 201
        assert r1.json()["risk_label"] == "low_risk"
        sensitive_values.update(
            {
                key1,
                r1.json()["submission_id"],
                r1.json()["result_id"],
                r1.headers["X-Request-ID"],
                "APP-METRIC-1",
            }
        )

        # 2. Idempotent replay of payload1 -> 200, increments ONLY replay counter.
        replay = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key1},
            json=payload1,
        )
        assert replay.status_code == 200
        assert replay.json()["result_id"] == r1.json()["result_id"]
        sensitive_values.add(replay.headers["X-Request-ID"])

        # 3. Live high_risk scoring (manual_entry).
        key2 = str(uuid7())
        r2 = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key2},
            json={
                "source_system": "manual_entry",
                "external_application_id": "APP-METRIC-2",
                "company_id": c1_id,
                "requested_amount": "500000.00",
                "currency": "EUR",
            },
        )
        assert r2.status_code == 201
        assert r2.json()["risk_label"] == "high_risk"
        sensitive_values.update(
            {
                key2,
                r2.json()["submission_id"],
                r2.json()["result_id"],
                r2.headers["X-Request-ID"],
                "APP-METRIC-2",
            }
        )

        # 4. Failed attempt due to MODEL_INPUT_INVALID (new_partner_feed).
        key3 = str(uuid7())
        r3 = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key3},
            json={
                "source_system": "new_partner_feed",
                "external_application_id": "APP-METRIC-3",
                "company_id": c2_id,
                "requested_amount": "10000.00",
                "currency": "EUR",
            },
        )
        assert r3.status_code == 422
        assert r3.json()["error_code"] == "MODEL_INPUT_INVALID"
        sensitive_values.update({key3, r3.headers["X-Request-ID"], "APP-METRIC-3"})

        # 5. Failed attempt due to MODEL_EXECUTION_FAILED (legacy_crm).
        class ExplodingModel:
            def predict(self, features: ModelInput) -> ModelOutput:
                del features
                raise RuntimeError("boom")

        async def _pinned_exploding(
            conn: object, cache: object, *, run_smoke_test: bool = True
        ) -> PinnedDeployment:
            del conn, cache, run_smoke_test
            active = (await client.get("/api/v1/scoring/model-deployments/active")).json()
            return PinnedDeployment(
                deployment_internal_id=1,
                deployment_uuid=UUID(active["deployment_id"]),
                version_uuid=UUID(active["model_version"]),
                model=ExplodingModel(),
            )

        monkeypatch.setattr(
            "src.api.scoring_submissions.resolve_active_deployment",
            _pinned_exploding,
        )
        key4 = str(uuid7())
        r4 = await client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": key4},
            json={
                "source_system": "legacy_crm",
                "external_application_id": "APP-METRIC-4",
                "company_id": c1_id,
                "requested_amount": "50000.00",
                "currency": "EUR",
            },
        )
        assert r4.status_code == 500
        assert r4.json()["error_code"] == "MODEL_EXECUTION_FAILED"
        sensitive_values.update({key4, r4.headers["X-Request-ID"], "APP-METRIC-4"})
        monkeypatch.undo()

        scrape_text = (await client.get("/metrics")).text
        metrics = _parse_metrics(scrape_text)

        # Attempts (2 successes, 2 errors; replay added 0 attempts).
        assert (
            _sample_value(
                metrics,
                "wcrs_scoring_attempts_total",
                source_system="legacy_crm",
                status="success",
            )
            == 1.0
        )
        assert (
            _sample_value(
                metrics,
                "wcrs_scoring_attempts_total",
                source_system="manual_entry",
                status="success",
            )
            == 1.0
        )
        assert (
            _sample_value(
                metrics,
                "wcrs_scoring_attempts_total",
                source_system="new_partner_feed",
                status="error",
            )
            == 1.0
        )
        assert (
            _sample_value(
                metrics,
                "wcrs_scoring_attempts_total",
                source_system="legacy_crm",
                status="error",
            )
            == 1.0
        )

        # Predictions (replay added 0 predictions; errors added 0 predictions).
        assert (
            _sample_value(
                metrics,
                "wcrs_predictions_total",
                source_system="legacy_crm",
                risk_label="low_risk",
            )
            == 1.0
        )
        assert (
            _sample_value(
                metrics,
                "wcrs_predictions_total",
                source_system="manual_entry",
                risk_label="high_risk",
            )
            == 1.0
        )
        assert sum(val for _, val in metrics.get("wcrs_predictions_total", [])) == 2.0

        # Scoring errors.
        assert (
            _sample_value(
                metrics,
                "wcrs_scoring_errors_total",
                source_system="new_partner_feed",
                error_code="MODEL_INPUT_INVALID",
            )
            == 1.0
        )
        assert (
            _sample_value(
                metrics,
                "wcrs_scoring_errors_total",
                source_system="legacy_crm",
                error_code="MODEL_EXECUTION_FAILED",
            )
            == 1.0
        )

        # Replays.
        assert (
            _sample_value(
                metrics,
                "wcrs_idempotency_replays_total",
                source_system="legacy_crm",
            )
            == 1.0
        )

        # Raw predictions untouched.
        assert metrics.get("wcrs_raw_predictions_total", []) == []

        # Scoring duration histogram counts, positive sum, and exact second buckets.
        assert (
            _sample_value(metrics, "wcrs_scoring_duration_seconds_count", status="success")
            == 2.0
        )
        assert (
            _sample_value(metrics, "wcrs_scoring_duration_seconds_count", status="error")
            == 2.0
        )
        assert (
            _sample_value(metrics, "wcrs_scoring_duration_seconds_sum", status="success")
            > 0.0
        )
        assert (
            _sample_value(metrics, "wcrs_scoring_duration_seconds_sum", status="error")
            > 0.0
        )
        success_buckets = [
            float(labels["le"])
            for labels, _ in metrics.get("wcrs_scoring_duration_seconds_bucket", [])
            if labels["status"] == "success"
        ]
        assert success_buckets == pytest.approx(_EXPECTED_SCORING_BUCKETS_SECONDS)

        # No inference queue metric and no sensitive IDs anywhere in metric labels/output.
        assert "wcrs_inference_queue_duration_seconds" not in metrics
        for sample_list in metrics.values():
            for labels, _ in sample_list:
                for label_val in labels.values():
                    assert label_val not in sensitive_values
        for sensitive in sensitive_values:
            assert sensitive not in scrape_text


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a PostgreSQL 18 test database",
)
@pytest.mark.anyio
async def test_concurrent_race_replays_increment_idempotency_replays_metric(
    isolated_postgres_database: sa.URL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Increment wcrs_idempotency_replays_total when concurrent races return the committed winner."""
    from src.api.deployments import resolve_active_deployment
    from src.api.scoring_submissions import (
        CreateScoringSubmissionRequest,
        compute_request_hash,
    )
    from src.db.models import Company, CompanyDetails, ScoringSubmission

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
        company_id = (
            await client_a.post(
                "/api/v1/business/companies",
                json={
                    "tax_id": "B99001122",
                    "name": "Race Metrics SL",
                    "ine_community_code": "13",
                    "nace_code": "K",
                },
            )
        ).json()["company_id"]
        await client_a.post(
            f"/api/v1/business/companies/{company_id}/details",
            json={
                "effective_at": "2025-01-01T00:00:00Z",
                "employees": 25,
                "annual_revenue": "1500000.00",
                "currency": "EUR",
            },
        )

        async with replica_a.state.db_engine.connect() as conn:
            snap_pk = await conn.scalar(
                sa.select(CompanyDetails.id)
                .join(Company, CompanyDetails.company_id == Company.id)
                .where(Company.uuid == UUID(company_id))
                .limit(1)
            )

        # 1. Both replicas compute concurrently and race on uq_live_success -> 1 winner + 1 replay.
        key_uq = str(uuid7())
        payload_uq = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-METRIC-RACE-UQ",
            "company_id": company_id,
            "requested_amount": "50000.00",
            "currency": "EUR",
        }
        parsed_uq = CreateScoringSubmissionRequest.model_validate(payload_uq)
        async with replica_a.state.db_engine.begin() as conn:
            await conn.execute(
                sa.insert(ScoringSubmission).values(
                    external_application_id=parsed_uq.external_application_id,
                    company_details_id=snap_pk,
                    idempotency_key=UUID(key_uq),
                    request_hash=compute_request_hash(parsed_uq),
                    requested_amount=parsed_uq.requested_amount,
                    currency=parsed_uq.currency,
                    fast_review_required=False,
                    referred_by_partner_channel=False,
                    source_system=parsed_uq.source_system,
                )
            )

        barrier_uq = asyncio.Barrier(2)

        async def _barrier_dep(
            conn: object, cache: object, **kwargs: object
        ) -> PinnedDeployment:
            pinned = await resolve_active_deployment(conn, cache, **kwargs)  # type: ignore[arg-type]
            await barrier_uq.wait()
            return pinned

        monkeypatch.setattr(
            "src.api.scoring_submissions.resolve_active_deployment", _barrier_dep
        )
        uq_a, uq_b = await asyncio.gather(
            client_a.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": key_uq},
                json=payload_uq,
            ),
            client_b.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": key_uq},
                json=payload_uq,
            ),
        )
        monkeypatch.undo()
        assert uq_a.status_code == 200
        assert uq_b.status_code == 200

        replays_after_uq = sum(
            [
                _sample_value(
                    _parse_metrics((await c.get("/metrics")).text),
                    "wcrs_idempotency_replays_total",
                    source_system="legacy_crm",
                )
                for c in (client_a, client_b)
            ]
        )
        assert replays_after_uq == 1.0

        # 2. One contender succeeds while the other fails and falls back to the winner -> +1 replay.
        key_mix = str(uuid7())
        payload_mix = {
            "source_system": "legacy_crm",
            "external_application_id": "APP-METRIC-RACE-MIX",
            "company_id": company_id,
            "requested_amount": "50000.00",
            "currency": "EUR",
        }
        parsed_mix = CreateScoringSubmissionRequest.model_validate(payload_mix)
        async with replica_a.state.db_engine.begin() as conn:
            await conn.execute(
                sa.insert(ScoringSubmission).values(
                    external_application_id=parsed_mix.external_application_id,
                    company_details_id=snap_pk,
                    idempotency_key=UUID(key_mix),
                    request_hash=compute_request_hash(parsed_mix),
                    requested_amount=parsed_mix.requested_amount,
                    currency=parsed_mix.currency,
                    fast_review_required=False,
                    referred_by_partner_channel=False,
                    source_system=parsed_mix.source_system,
                )
            )

        class FailingModel:
            def predict(self, features: ModelInput) -> ModelOutput:
                del features
                raise RuntimeError("transient race error")

        barrier_mix = asyncio.Barrier(2)
        winner_committed = asyncio.Event()
        call_counter = 0

        async def _mixed_dep(
            conn: object, cache: object, **kwargs: object
        ) -> PinnedDeployment:
            nonlocal call_counter
            call_counter += 1
            idx = call_counter
            real_pinned = await resolve_active_deployment(conn, cache, **kwargs)  # type: ignore[arg-type]
            await barrier_mix.wait()
            if idx == 1:
                return real_pinned
            await winner_committed.wait()
            return PinnedDeployment(
                deployment_internal_id=real_pinned.deployment_internal_id,
                deployment_uuid=real_pinned.deployment_uuid,
                version_uuid=real_pinned.version_uuid,
                model=FailingModel(),
            )

        from src.api import scoring_submissions as ss_mod

        orig_persist_success = ss_mod._persist_live_success

        async def _signal_persist_success(
            *args: object, **kwargs: object
        ) -> tuple[object, bool]:
            res = await orig_persist_success(*args, **kwargs)  # type: ignore[arg-type]
            winner_committed.set()
            return res

        monkeypatch.setattr(
            "src.api.scoring_submissions.resolve_active_deployment", _mixed_dep
        )
        monkeypatch.setattr(
            "src.api.scoring_submissions._persist_live_success", _signal_persist_success
        )
        mix_a, mix_b = await asyncio.gather(
            client_a.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": key_mix},
                json=payload_mix,
            ),
            client_b.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": key_mix},
                json=payload_mix,
            ),
        )
        monkeypatch.undo()
        assert mix_a.status_code == 200
        assert mix_b.status_code == 200

        replays_after_mix = sum(
            [
                _sample_value(
                    _parse_metrics((await c.get("/metrics")).text),
                    "wcrs_idempotency_replays_total",
                    source_system="legacy_crm",
                )
                for c in (client_a, client_b)
            ]
        )
        assert replays_after_mix == 2.0
