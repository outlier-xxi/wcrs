"""PostgreSQL integration tests for prediction high-risk share and baseline comparison."""

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid7

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from src.db.models import (
    CompanyDetails,
    Model,
    ModelDeployment,
    ModelVersion,
    ScoringResult,
    ScoringSubmission,
)
from src.monitoring.baselines import BaselineError, BaselineStore, build_baseline
from src.monitoring.predictions import evaluate_prediction_drift
from src.monitoring.readiness import evaluate_window_readiness

pytestmark = pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for prediction drift integration tests",
)


def _write_dataset(
    root: Path,
    *,
    version: str,
    rows: list[dict[str, object]],
) -> Path:
    """Create a validated synthetic dataset directory."""
    dataset_dir = root / version
    dataset_dir.mkdir(parents=True, exist_ok=True)
    raw_bytes = ("\n".join(json.dumps(row) for row in rows) + "\n").encode("utf-8")
    (dataset_dir / "dataset.jsonl").write_bytes(raw_bytes)
    (dataset_dir / "stats.json").write_text(
        json.dumps(
            {
                "version": version,
                "row_count": len(rows),
                "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    return dataset_dir


async def _insert_live_prediction(
    conn: AsyncConnection,
    *,
    details_id: int,
    deployment_id: int,
    created_at: datetime,
    external_application_id: str,
    risk_label: str,
    execution_mode: str = "live",
    status: str = "success",
) -> None:
    """Insert one scoring submission and result."""
    sub_id = await conn.scalar(
        sa.insert(ScoringSubmission)
        .values(
            company_details_id=details_id,
            source_system="legacy_crm",
            external_application_id=external_application_id,
            idempotency_key=uuid7(),
            request_hash=bytes(32),
            requested_amount=Decimal("50000.00"),
            currency="EUR",
        )
        .returning(ScoringSubmission.id)
    )
    assert sub_id is not None
    await conn.execute(
        sa.insert(ScoringResult).values(
            scoring_submission_id=sub_id,
            model_deployment_id=deployment_id,
            created_at=created_at,
            latency_ms=4,
            execution_mode=execution_mode,
            status=status,
            risk_label=risk_label if status == "success" else None,
            error_code=None if status == "success" else "MODEL_INPUT_INVALID",
        )
    )


@pytest.mark.anyio
async def test_prediction_drift_rise_from_zero_and_decrease_from_positive_baseline(
    isolated_monitor_database: tuple[sa.URL, sa.URL],
    tmp_path: Path,
) -> None:
    """Verify 0%->20% (+20 pp) rise and decrease (negative pp) on ready windows."""
    app_url, monitor_url = isolated_monitor_database
    app_engine = create_async_engine(app_url)
    monitor_engine = create_async_engine(monitor_url)
    profiles_dir = tmp_path / "profiles"

    try:
        # Dataset 0.0.1 with 10 rows: all low_risk under seeded 0.20 ceiling -> 0% baseline.
        ds_001_rows = [
            {
                "application_id": f"DS1-{i:04d}",
                "employees": 10,
                "annual_revenue": 1000000.0,
                "requested_amount": 100000.0,
            }
            for i in range(10)
        ]
        ds_001 = _write_dataset(tmp_path / "datasets", version="0.0.1", rows=ds_001_rows)

        # Dataset 0.0.2 with 10 rows: 4 high_risk (40% baseline) under 0.20 ceiling.
        ds_002_rows = [
            {
                "application_id": f"DS2-{i:04d}",
                "employees": 10,
                "annual_revenue": 1000000.0,
                "requested_amount": 250000.0 if i < 4 else 100000.0,
            }
            for i in range(10)
        ]
        ds_002 = _write_dataset(tmp_path / "datasets", version="0.0.2", rows=ds_002_rows)

        t0 = datetime.now(UTC)
        async with app_engine.begin() as app_conn:
            details_id = await app_conn.scalar(sa.select(sa.func.min(CompanyDetails.id)))
            model_id = await app_conn.scalar(sa.select(Model.id).limit(1))
            d1_id, d1_uuid = (
                await app_conn.execute(
                    sa.select(ModelDeployment.id, ModelDeployment.uuid)
                    .order_by(ModelDeployment.deployed_at.desc(), ModelDeployment.id.desc())
                    .limit(1)
                )
            ).one()
            v1_uuid = await app_conn.scalar(
                sa.select(ModelVersion.version).limit(1)
            )
            assert details_id is not None and model_id is not None and v1_uuid is not None

            build_baseline(
                dataset_dir=ds_001,
                output_dir=profiles_dir,
                model_version=v1_uuid,
                implementation="heuristic_v1",
                params={
                    "revenue_per_employee_floor": "40000",
                    "requested_to_revenue_ceiling": "0.20",
                },
            )

            # Collecting state (5 < 10): no prediction drift metrics emitted yet.
            for idx in range(5):
                await _insert_live_prediction(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d1_id,
                    created_at=t0 - timedelta(minutes=idx + 1),
                    external_application_id=f"RISE-COL-{idx}",
                    risk_label="low_risk",
                )

        store = BaselineStore(profiles_dir)
        async with monitor_engine.connect() as mon_conn:
            snap_collecting = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=10, evaluated_at=t0
            )
            pred_collecting = await evaluate_prediction_drift(
                mon_conn, snapshot=snap_collecting, baseline_store=store
            )
        assert pred_collecting == ()

        # Complete 20 observations on D1: 4 high_risk + 16 low_risk = 20% live share (+20.0 pp).
        # Also add shadow/error rows that must be ignored.
        async with app_engine.begin() as app_conn:
            for idx in range(5, 20):
                await _insert_live_prediction(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d1_id,
                    created_at=t0 - timedelta(minutes=idx + 1),
                    external_application_id=f"RISE-RDY-{idx}",
                    risk_label="high_risk" if idx < 9 else "low_risk",
                )
            await _insert_live_prediction(
                app_conn,
                details_id=details_id,
                deployment_id=d1_id,
                created_at=t0 - timedelta(minutes=30),
                external_application_id="IGNORED-SHADOW",
                risk_label="high_risk",
                execution_mode="shadow",
            )
            await _insert_live_prediction(
                app_conn,
                details_id=details_id,
                deployment_id=d1_id,
                created_at=t0 - timedelta(minutes=31),
                external_application_id="IGNORED-ERROR",
                risk_label="high_risk",
                status="error",
            )

            # Deploy V2 with 40% baseline on 0.0.2 and score 10 live rows with 1 high_risk (10% -> -30.0 pp).
            v2_id, v2_uuid = (
                await app_conn.execute(
                    sa.insert(ModelVersion)
                    .values(
                        model_id=model_id,
                        implementation="src.scoring.heuristic.HeuristicRiskModel",
                        code_version="b096312b22570259027a8ee147d312bffec8d7ca",
                        params={
                            "revenue_per_employee_floor": "40000",
                            "requested_to_revenue_ceiling": "0.20",
                        },
                        artifact_uri=None,
                        artifact_hash=b"\x02" * 32,
                        artifact_format="json",
                        training_dataset_version="0.0.2",
                    )
                    .returning(ModelVersion.id, ModelVersion.version)
                )
            ).one()
            build_baseline(
                dataset_dir=ds_002,
                output_dir=profiles_dir,
                model_version=v2_uuid,
                implementation="heuristic_v1",
                params={
                    "revenue_per_employee_floor": "40000",
                    "requested_to_revenue_ceiling": "0.20",
                },
            )
            d2_id, d2_uuid = (
                await app_conn.execute(
                    sa.insert(ModelDeployment)
                    .values(model_version_id=v2_id, deployed_at=t0 + timedelta(minutes=1))
                    .returning(ModelDeployment.id, ModelDeployment.uuid)
                )
            ).one()
            for idx in range(10):
                await _insert_live_prediction(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d2_id,
                    created_at=t0 + timedelta(minutes=2, seconds=idx),
                    external_application_id=f"DEC-{idx}",
                    risk_label="high_risk" if idx == 0 else "low_risk",
                )

        t_eval = t0 + timedelta(minutes=5)
        async with monitor_engine.connect() as mon_conn:
            snap_ready = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=10, evaluated_at=t_eval
            )
            pred_metrics = await evaluate_prediction_drift(
                mon_conn, snapshot=snap_ready, baseline_store=store
            )

        by_dep = {m.deployment_id: m for m in pred_metrics}
        assert set(by_dep.keys()) == {d1_uuid, d2_uuid}

        m1 = by_dep[d1_uuid]
        assert m1.model_version == v1_uuid
        assert m1.dataset_version == "0.0.1"
        assert m1.observation_count == 20
        assert m1.high_risk_count == 4
        assert m1.live_high_risk_share == pytest.approx(0.20)
        assert m1.baseline_available is True
        assert m1.baseline_high_risk_share == pytest.approx(0.0)
        assert m1.high_risk_share_change_pp == pytest.approx(20.0)

        m2 = by_dep[d2_uuid]
        assert m2.model_version == v2_uuid
        assert m2.dataset_version == "0.0.2"
        assert m2.observation_count == 10
        assert m2.high_risk_count == 1
        assert m2.live_high_risk_share == pytest.approx(0.10)
        assert m2.baseline_available is True
        assert m2.baseline_high_risk_share == pytest.approx(0.40)
        assert m2.high_risk_share_change_pp == pytest.approx(-30.0)
    finally:
        await app_engine.dispose()
        await monitor_engine.dispose()


@pytest.mark.anyio
async def test_prediction_drift_unavailable_baseline_tampered_file_and_rollback(
    isolated_monitor_database: tuple[sa.URL, sa.URL],
    tmp_path: Path,
) -> None:
    """Verify unavailable vs measured zero, tampered failure, and rollback restoring V1 baseline."""
    app_url, monitor_url = isolated_monitor_database
    app_engine = create_async_engine(app_url)
    monitor_engine = create_async_engine(monitor_url)
    profiles_dir = tmp_path / "profiles"

    try:
        ds_001_rows = [
            {
                "application_id": f"DS1-{i:04d}",
                "employees": 10,
                "annual_revenue": 1000000.0,
                "requested_amount": 100000.0,
            }
            for i in range(10)
        ]
        ds_001 = _write_dataset(tmp_path / "datasets", version="0.0.1", rows=ds_001_rows)

        t0 = datetime.now(UTC)
        async with app_engine.begin() as app_conn:
            details_id = await app_conn.scalar(sa.select(sa.func.min(CompanyDetails.id)))
            model_id = await app_conn.scalar(sa.select(Model.id).limit(1))
            d1_id, d1_uuid = (
                await app_conn.execute(
                    sa.select(ModelDeployment.id, ModelDeployment.uuid)
                    .order_by(ModelDeployment.deployed_at.desc(), ModelDeployment.id.desc())
                    .limit(1)
                )
            ).one()
            v1_id, v1_uuid = (
                await app_conn.execute(
                    sa.select(ModelVersion.id, ModelVersion.version).limit(1)
                )
            ).one()
            assert details_id is not None and model_id is not None

            # Build V1 baseline (measured 0%), do NOT build V2 baseline (unavailable).
            v1_baseline_path = build_baseline(
                dataset_dir=ds_001,
                output_dir=profiles_dir,
                model_version=v1_uuid,
                implementation="heuristic_v1",
                params={
                    "revenue_per_employee_floor": "40000",
                    "requested_to_revenue_ceiling": "0.20",
                },
            )

            # D1 (V1): 10 obs, 2 high_risk (20%).
            for idx in range(10):
                await _insert_live_prediction(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d1_id,
                    created_at=t0 - timedelta(minutes=idx + 1),
                    external_application_id=f"RB-D1-{idx}",
                    risk_label="high_risk" if idx < 2 else "low_risk",
                )

            # D2 (V2 without baseline file): 10 obs, 5 high_risk (50%).
            v2_id, v2_uuid = (
                await app_conn.execute(
                    sa.insert(ModelVersion)
                    .values(
                        model_id=model_id,
                        implementation="src.scoring.heuristic.HeuristicRiskModel",
                        code_version="b096312b22570259027a8ee147d312bffec8d7ca",
                        params={
                            "revenue_per_employee_floor": "40000",
                            "requested_to_revenue_ceiling": "0.15",
                        },
                        artifact_uri=None,
                        artifact_hash=b"\x03" * 32,
                        artifact_format="json",
                        training_dataset_version="0.0.1",
                    )
                    .returning(ModelVersion.id, ModelVersion.version)
                )
            ).one()
            d2_id, d2_uuid = (
                await app_conn.execute(
                    sa.insert(ModelDeployment)
                    .values(model_version_id=v2_id, deployed_at=t0 + timedelta(minutes=1))
                    .returning(ModelDeployment.id, ModelDeployment.uuid)
                )
            ).one()
            for idx in range(10):
                await _insert_live_prediction(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d2_id,
                    created_at=t0 + timedelta(minutes=2, seconds=idx),
                    external_application_id=f"RB-D2-{idx}",
                    risk_label="high_risk" if idx < 5 else "low_risk",
                )

            # D3 (Rollback to V1): 10 obs, 3 high_risk (30%).
            d3_id, d3_uuid = (
                await app_conn.execute(
                    sa.insert(ModelDeployment)
                    .values(model_version_id=v1_id, deployed_at=t0 + timedelta(minutes=5))
                    .returning(ModelDeployment.id, ModelDeployment.uuid)
                )
            ).one()
            for idx in range(10):
                await _insert_live_prediction(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d3_id,
                    created_at=t0 + timedelta(minutes=6, seconds=idx),
                    external_application_id=f"RB-D3-{idx}",
                    risk_label="high_risk" if idx < 3 else "low_risk",
                )

        t_eval = t0 + timedelta(minutes=10)
        store = BaselineStore(profiles_dir)
        async with monitor_engine.connect() as mon_conn:
            snap = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=10, evaluated_at=t_eval
            )
            pred_metrics = await evaluate_prediction_drift(
                mon_conn, snapshot=snap, baseline_store=store
            )

        by_dep = {m.deployment_id: m for m in pred_metrics}
        assert set(by_dep.keys()) == {d1_uuid, d2_uuid, d3_uuid}

        # D1: measured 0% baseline -> +20.0 pp.
        assert by_dep[d1_uuid].baseline_available is True
        assert by_dep[d1_uuid].baseline_high_risk_share == 0.0
        assert by_dep[d1_uuid].high_risk_share_change_pp == pytest.approx(20.0)

        # D2: unavailable baseline -> baseline_available=False, baseline/change omitted (None).
        assert by_dep[d2_uuid].model_version == v2_uuid
        assert by_dep[d2_uuid].live_high_risk_share == pytest.approx(0.50)
        assert by_dep[d2_uuid].baseline_available is False
        assert by_dep[d2_uuid].baseline_high_risk_share is None
        assert by_dep[d2_uuid].high_risk_share_change_pp is None

        # D3: rollback restores V1's measured 0% baseline in its separate window -> +30.0 pp.
        assert by_dep[d3_uuid].model_version == v1_uuid
        assert by_dep[d3_uuid].live_high_risk_share == pytest.approx(0.30)
        assert by_dep[d3_uuid].baseline_available is True
        assert by_dep[d3_uuid].baseline_high_risk_share == 0.0
        assert by_dep[d3_uuid].high_risk_share_change_pp == pytest.approx(30.0)

        # Tampered V1 baseline file raises BaselineError on fresh store.
        v1_baseline_path.write_text("{tampered", encoding="utf-8")
        async with monitor_engine.connect() as mon_conn:
            with pytest.raises(BaselineError):
                await evaluate_prediction_drift(
                    mon_conn, snapshot=snap, baseline_store=BaselineStore(profiles_dir)
                )
    finally:
        await app_engine.dispose()
        await monitor_engine.dispose()
