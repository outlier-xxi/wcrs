"""PostgreSQL integration tests for drift monitor readiness queries."""

import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.app import create_app
from src.common.settings import Settings
from src.db.models import CompanyDetails, ModelDeployment, ScoringResult
from src.monitoring.readiness import ReadinessState, evaluate_window_readiness
from tests.postgres_helpers import submission_insert

pytestmark = pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for drift monitor readiness tests",
)

SEEDED_VERSION_UUID = UUID("01a28607-4fe5-7155-bc94-3bc911114feb")


def _app_settings(url: sa.URL) -> Settings:
    """Build isolated Service API settings from a disposable PostgreSQL URL."""
    assert url.host and url.port and url.database and url.username and url.password
    return Settings(
        _env_file=None,
        db_host=url.host,
        db_port=url.port,
        db_name=url.database,
        db_user=url.username,
        db_password=SecretStr(url.password),
    )


async def _insert_live_result(
    conn: sa.ext.asyncio.AsyncConnection,
    *,
    details_id: int,
    deployment_id: int,
    created_at: datetime,
    external_application_id: str,
    execution_mode: str = "live",
    status: str = "success",
) -> int:
    """Insert one submission and scoring_results row with an explicit result timestamp."""
    sub_id = await conn.scalar(
        submission_insert(
            company_details_id=details_id,
            source_system="legacy_crm",
            external_application_id=external_application_id,
            idempotency_key=uuid7(),
        ).returning(sa.column("id"))
    )
    assert sub_id is not None
    values: dict[str, object] = {
        "scoring_submission_id": sub_id,
        "model_deployment_id": deployment_id,
        "created_at": created_at,
        "latency_ms": 5,
        "execution_mode": execution_mode,
        "status": status,
    }
    if status == "success":
        values["risk_label"] = "low_risk"
    else:
        values["error_code"] = "MODEL_INPUT_INVALID"
    await conn.execute(sa.insert(ScoringResult).values(**values))
    return sub_id


@pytest.mark.anyio
async def test_readiness_counts_window_boundaries_retries_reassessments_and_rollbacks(
    isolated_monitor_database: tuple[sa.URL, sa.URL],
) -> None:
    """Count each successful live submission once per deployment across window and rollbacks."""
    app_url, monitor_url = isolated_monitor_database
    app_engine = create_async_engine(app_url)
    monitor_engine = create_async_engine(monitor_url)

    try:
        # 1. Fresh seeded DB: active deployment with 0 results -> empty state.
        t0 = datetime.now(UTC)
        async with monitor_engine.connect() as mon_conn:
            snapshot_empty = await evaluate_window_readiness(
                mon_conn,
                window=timedelta(hours=24),
                min_samples=3,
                evaluated_at=t0,
            )

        assert len(snapshot_empty.deployments) == 1
        active_empty = snapshot_empty.deployments[0]
        assert active_empty.model_version == SEEDED_VERSION_UUID
        assert active_empty.observation_count == 0
        assert active_empty.min_samples == 3
        assert active_empty.state == ReadinessState.EMPTY
        assert active_empty.is_ready is False
        assert active_empty.is_active is True

        # 2. Boundary & outcome filtering on D1 via wcrs_app connection.
        async with app_engine.begin() as app_conn:
            details_id = await app_conn.scalar(sa.select(sa.func.min(CompanyDetails.id)))
            d1_id, d1_uuid = (
                await app_conn.execute(
                    sa.select(ModelDeployment.id, ModelDeployment.uuid)
                    .order_by(ModelDeployment.deployed_at.desc(), ModelDeployment.id.desc())
                    .limit(1)
                )
            ).one()
            assert details_id is not None

            window_start = t0 - timedelta(hours=24)
            # Strictly before window -> excluded.
            await _insert_live_result(
                app_conn,
                details_id=details_id,
                deployment_id=d1_id,
                created_at=window_start - timedelta(microseconds=1),
                external_application_id="APP-BEFORE",
            )
            # Strictly after evaluated_at (and still in the future during step 3) -> excluded.
            await _insert_live_result(
                app_conn,
                details_id=details_id,
                deployment_id=d1_id,
                created_at=t0 + timedelta(minutes=5),
                external_application_id="APP-AFTER",
            )
            # Exactly at window_start -> included (1).
            retry_sub_id = await _insert_live_result(
                app_conn,
                details_id=details_id,
                deployment_id=d1_id,
                created_at=window_start,
                external_application_id="APP-RETRY",
                status="error",
            )
            # Retry of failed submission succeeds at t0 - 1h -> counts once (1).
            await app_conn.execute(
                sa.insert(ScoringResult).values(
                    scoring_submission_id=retry_sub_id,
                    model_deployment_id=d1_id,
                    created_at=t0 - timedelta(hours=1),
                    latency_ms=4,
                    execution_mode="live",
                    status="success",
                    risk_label="low_risk",
                )
            )
            # Shadow and replay on same submission -> contribute nothing.
            for mode in ("shadow", "replay"):
                await app_conn.execute(
                    sa.insert(ScoringResult).values(
                        scoring_submission_id=retry_sub_id,
                        model_deployment_id=d1_id,
                        created_at=t0 - timedelta(minutes=30),
                        latency_ms=3,
                        execution_mode=mode,
                        status="success",
                        risk_label="low_risk",
                    )
                )
            # Separate failed submission -> contributes nothing.
            await _insert_live_result(
                app_conn,
                details_id=details_id,
                deployment_id=d1_id,
                created_at=t0 - timedelta(minutes=10),
                external_application_id="APP-FAILED-ONLY",
                status="error",
            )
            # Exactly at evaluated_at -> included (2: collecting < 3).
            await _insert_live_result(
                app_conn,
                details_id=details_id,
                deployment_id=d1_id,
                created_at=t0,
                external_application_id="APP-EDGE-END",
            )

        async with monitor_engine.connect() as mon_conn:
            snapshot_collecting = await evaluate_window_readiness(
                mon_conn,
                window=timedelta(hours=24),
                min_samples=3,
                evaluated_at=t0,
            )

        assert len(snapshot_collecting.deployments) == 1
        d1_collecting = snapshot_collecting.deployments[0]
        assert d1_collecting.deployment_id == d1_uuid
        assert d1_collecting.observation_count == 2
        assert d1_collecting.state == ReadinessState.COLLECTING
        assert d1_collecting.is_ready is False
        assert d1_collecting.is_active is True

        # 3. Exercise live HTTP API: Raw prediction (0), live submission + replay (1),
        # Reassessment (+1), rollout to V2 (D2), and rollback to V1 (D3 with 0 results).
        api_app = create_app(_app_settings(app_url))
        async with (
            api_app.router.lifespan_context(api_app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api_app),
                base_url="http://testserver",
            ) as client,
        ):
            company = (
                await client.post(
                    "/api/v1/business/companies",
                    json={
                        "tax_id": "B12345678",
                        "name": "Monitor Test Co",
                        "ine_community_code": "13",
                        "nace_code": "K",
                    },
                )
            ).json()
            company_id = company["company_id"]
            await client.post(
                f"/api/v1/business/companies/{company_id}/details",
                json={
                    "effective_at": "2026-01-01T00:00:00Z",
                    "employees": 20,
                    "annual_revenue": "1000000.00",
                    "currency": "EUR",
                },
            )

            # Raw prediction -> contributes nothing.
            raw_resp = await client.post(
                "/api/v1/scoring/predictions",
                json={
                    "annual_revenue": "1000000.00",
                    "employees": 20,
                    "requested_amount": "100000.00",
                    "currency": "EUR",
                },
            )
            assert raw_resp.status_code == 200

            # Live submission + idempotent replay -> counts once.
            idem_key = str(uuid7())
            sub_body = {
                "source_system": "legacy_crm",
                "external_application_id": "APP-LIVE-1",
                "company_id": company_id,
                "requested_amount": "100000.00",
                "currency": "EUR",
            }
            assert (
                await client.post(
                    "/api/v1/business/scoring-submissions",
                    headers={"Idempotency-Key": idem_key},
                    json=sub_body,
                )
            ).status_code == 201
            assert (
                await client.post(
                    "/api/v1/business/scoring-submissions",
                    headers={"Idempotency-Key": idem_key},
                    json=sub_body,
                )
            ).status_code == 200

            # Reassessment for same Application -> counts as a second submission.
            assert (
                await client.post(
                    "/api/v1/business/scoring-submissions",
                    headers={"Idempotency-Key": str(uuid7())},
                    json=sub_body,
                )
            ).status_code == 201

            # Check D1 is now ready (2 historical + 2 API = 4 >= 3).
            async with monitor_engine.connect() as mon_conn:
                snapshot_ready = await evaluate_window_readiness(
                    mon_conn,
                    window=timedelta(hours=24),
                    min_samples=3,
                    evaluated_at=None,
                )
            assert len(snapshot_ready.deployments) == 1
            d1_ready = snapshot_ready.deployments[0]
            assert d1_ready.deployment_id == d1_uuid
            assert d1_ready.observation_count == 4
            assert d1_ready.state == ReadinessState.READY
            assert d1_ready.is_ready is True
            assert d1_ready.is_active is True

            # Rollout V2 -> D2, score 1 live submission on D2, then rollback to V1 -> D3 (0 results).
            model_id = (
                await client.get("/api/v1/scoring/model-deployments/active")
            ).json()["model_id"]
            v2_id = (
                await client.post(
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
            ).json()["version_id"]
            d2_uuid = UUID(
                (
                    await client.post(
                        "/api/v1/scoring/model-deployments",
                        json={
                            "model_version": v2_id,
                            "expected_active_deployment_id": str(d1_uuid),
                        },
                    )
                ).json()["deployment_id"]
            )
            assert (
                await client.post(
                    "/api/v1/business/scoring-submissions",
                    headers={"Idempotency-Key": str(uuid7())},
                    json={**sub_body, "external_application_id": "APP-LIVE-V2"},
                )
            ).status_code == 201

            d3_uuid = UUID(
                (
                    await client.post(
                        "/api/v1/scoring/model-deployments",
                        json={
                            "model_version": str(SEEDED_VERSION_UUID),
                            "expected_active_deployment_id": str(d2_uuid),
                        },
                    )
                ).json()["deployment_id"]
            )

        async with monitor_engine.connect() as mon_conn:
            snapshot_rollback = await evaluate_window_readiness(
                mon_conn,
                window=timedelta(hours=24),
                min_samples=3,
                evaluated_at=None,
            )

        by_dep = {item.deployment_id: item for item in snapshot_rollback.deployments}
        assert set(by_dep.keys()) == {d1_uuid, d2_uuid, d3_uuid}

        assert by_dep[d1_uuid].observation_count == 4
        assert by_dep[d1_uuid].state == ReadinessState.READY
        assert by_dep[d1_uuid].is_ready is True
        assert by_dep[d1_uuid].is_active is False

        assert by_dep[d2_uuid].observation_count == 1
        assert by_dep[d2_uuid].model_version == UUID(v2_id)
        assert by_dep[d2_uuid].state == ReadinessState.COLLECTING
        assert by_dep[d2_uuid].is_ready is False
        assert by_dep[d2_uuid].is_active is False

        assert by_dep[d3_uuid].observation_count == 0
        assert by_dep[d3_uuid].model_version == SEEDED_VERSION_UUID
        assert by_dep[d3_uuid].state == ReadinessState.EMPTY
        assert by_dep[d3_uuid].is_ready is False
        assert by_dep[d3_uuid].is_active is True

        # 4. Once old inactive deployments age past the window, only the active deployment remains.
        future_eval = datetime.now(UTC) + timedelta(hours=25)
        async with monitor_engine.connect() as mon_conn:
            snapshot_aged = await evaluate_window_readiness(
                mon_conn,
                window=timedelta(hours=24),
                min_samples=3,
                evaluated_at=future_eval,
            )

        assert len(snapshot_aged.deployments) == 1
        assert snapshot_aged.deployments[0].deployment_id == d3_uuid
        assert snapshot_aged.deployments[0].observation_count == 0
        assert snapshot_aged.deployments[0].state == ReadinessState.EMPTY
        assert snapshot_aged.deployments[0].is_active is True
    finally:
        await app_engine.dispose()
        await monitor_engine.dispose()
