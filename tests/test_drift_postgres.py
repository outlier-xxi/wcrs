"""PostgreSQL integration tests for requested_amount drift and baseline selection."""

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
from src.monitoring.drift import evaluate_window_drift
from src.monitoring.profiles import ProfileError, ProfileStore, build_profile
from src.monitoring.readiness import evaluate_window_readiness

pytestmark = pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for drift evaluation integration tests",
)

SEEDED_DATASET_DIR = Path("/home/rin/project/nc-wcrs/data/dataset/0.0.1")


def _write_synthetic_dataset(
    root: Path, *, version: str, amounts: list[float]
) -> Path:
    """Create a validated synthetic dataset directory for testing baseline switching."""
    dataset_dir = root / version
    dataset_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {"application_id": f"SYN-{i:04d}", "requested_amount": amount}
        for i, amount in enumerate(amounts)
    ]
    raw_bytes = ("\n".join(json.dumps(r) for r in rows) + "\n").encode("utf-8")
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


async def _insert_live_amount(
    conn: AsyncConnection,
    *,
    details_id: int,
    deployment_id: int,
    created_at: datetime,
    external_application_id: str,
    requested_amount: Decimal,
) -> None:
    """Insert one successful live scoring submission and result."""
    sub_id = await conn.scalar(
        sa.insert(ScoringSubmission)
        .values(
            company_details_id=details_id,
            source_system="legacy_crm",
            external_application_id=external_application_id,
            idempotency_key=uuid7(),
            request_hash=bytes(32),
            requested_amount=requested_amount,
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
            execution_mode="live",
            status="success",
            risk_label="low_risk",
        )
    )


@pytest.mark.anyio
async def test_requested_amount_drift_identical_shifted_out_of_range_and_failures(
    isolated_monitor_database: tuple[sa.URL, sa.URL],
    tmp_path: Path,
) -> None:
    """Verify identical, shifted, and out-of-range amounts plus missing/corrupt profile failures."""
    app_url, monitor_url = isolated_monitor_database
    app_engine = create_async_engine(app_url)
    monitor_engine = create_async_engine(monitor_url)
    profiles_dir = tmp_path / "profiles"

    try:
        # Build a synthetic 0.0.1 profile with 20 observations spanning 1000..20000.
        base_amounts = [1000.0 * (i + 1) for i in range(20)]
        ds1 = _write_synthetic_dataset(tmp_path / "datasets", version="0.0.1", amounts=base_amounts)
        profile_001_path = build_profile(ds1, profiles_dir)

        t0 = datetime.now(UTC)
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

            # 1. Insert 10 identical observations -> collecting (< 20) emits no drift metrics.
            for idx, amount in enumerate(base_amounts[:10]):
                await _insert_live_amount(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d1_id,
                    created_at=t0 - timedelta(hours=2, minutes=idx),
                    external_application_id=f"IDENT-{idx}",
                    requested_amount=Decimal(f"{amount:.2f}"),
                )

        store = ProfileStore(profiles_dir)
        async with monitor_engine.connect() as mon_conn:
            snap_collecting = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=20, evaluated_at=t0
            )
            drift_collecting = await evaluate_window_drift(
                mon_conn, snapshot=snap_collecting, profile_store=store
            )
        assert drift_collecting.feature_metrics == ()

        # 2. Complete the remaining 10 identical observations -> PSI == 0, KS == 0, pvalue == 1.
        async with app_engine.begin() as app_conn:
            for idx, amount in enumerate(base_amounts[10:], start=10):
                await _insert_live_amount(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d1_id,
                    created_at=t0 - timedelta(hours=2, minutes=idx),
                    external_application_id=f"IDENT-{idx}",
                    requested_amount=Decimal(f"{amount:.2f}"),
                )

        async with monitor_engine.connect() as mon_conn:
            snap_ident = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=20, evaluated_at=t0
            )
            drift_ident = await evaluate_window_drift(
                mon_conn, snapshot=snap_ident, profile_store=store
            )
        assert len(drift_ident.feature_metrics) == 1
        m_ident = drift_ident.feature_metrics[0]
        assert m_ident.deployment_id == d1_uuid
        assert m_ident.dataset_version == "0.0.1"
        assert m_ident.feature == "requested_amount"
        assert m_ident.psi == pytest.approx(0.0, abs=1e-12)
        assert m_ident.ks_statistic == pytest.approx(0.0, abs=1e-12)
        assert m_ident.ks_pvalue == pytest.approx(1.0, abs=1e-12)

        # 3. Missing profile directory -> raises ProfileError.
        missing_store = ProfileStore(tmp_path / "missing_profiles")
        async with monitor_engine.connect() as mon_conn:
            with pytest.raises(ProfileError, match="Missing"):
                await evaluate_window_drift(
                    mon_conn, snapshot=snap_ident, profile_store=missing_store
                )

        # 4. Corrupted profile on fresh store -> raises ProfileError.
        corrupt_dir = tmp_path / "corrupt_profiles"
        corrupt_ds = _write_synthetic_dataset(
            tmp_path / "datasets_c", version="0.0.1", amounts=base_amounts
        )
        corrupt_path = build_profile(corrupt_ds, corrupt_dir)
        corrupt_path.write_text("{corrupt", encoding="utf-8")
        async with monitor_engine.connect() as mon_conn:
            with pytest.raises(ProfileError):
                await evaluate_window_drift(
                    mon_conn, snapshot=snap_ident, profile_store=ProfileStore(corrupt_dir)
                )

        # 5. Shifted + out-of-range amounts (below min 1000 & above max 20000, leaving empty middle bins).
        t1 = t0 + timedelta(hours=30)
        async with app_engine.begin() as app_conn:
            # 10 values well below reference min (10.00..100.00) + 10 well above reference max (250000..500000).
            for idx in range(10):
                await _insert_live_amount(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d1_id,
                    created_at=t1 - timedelta(minutes=idx + 1),
                    external_application_id=f"OOR-LOW-{idx}",
                    requested_amount=Decimal(f"{10.0 * (idx + 1):.2f}"),
                )
                await _insert_live_amount(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d1_id,
                    created_at=t1 - timedelta(minutes=idx + 20),
                    external_application_id=f"OOR-HIGH-{idx}",
                    requested_amount=Decimal(f"{250000.0 + 10000.0 * idx:.2f}"),
                )

        assert profile_001_path.is_file()
        async with monitor_engine.connect() as mon_conn:
            snap_oor = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=20, evaluated_at=t1
            )
            drift_oor = await evaluate_window_drift(
                mon_conn, snapshot=snap_oor, profile_store=store
            )
        assert len(drift_oor.feature_metrics) == 1
        m_oor = drift_oor.feature_metrics[0]
        assert m_oor.psi > 0.25
        assert m_oor.ks_statistic >= 0.5
        assert m_oor.ks_pvalue < 0.05
    finally:
        await app_engine.dispose()
        await monitor_engine.dispose()


@pytest.mark.anyio
async def test_profile_publication_deployment_selection_and_rollback_windows(
    isolated_monitor_database: tuple[sa.URL, sa.URL],
    tmp_path: Path,
) -> None:
    """Verify publishing a profile does not change selection; rollout and rollback switch baselines."""
    app_url, monitor_url = isolated_monitor_database
    app_engine = create_async_engine(app_url)
    monitor_engine = create_async_engine(monitor_url)
    profiles_dir = tmp_path / "profiles"

    try:
        amounts_v1 = [1000.0 * (i + 1) for i in range(20)]
        amounts_v2 = [50000.0 * (i + 1) for i in range(20)]
        build_profile(
            _write_synthetic_dataset(tmp_path / "datasets", version="0.0.1", amounts=amounts_v1),
            profiles_dir,
        )
        store = ProfileStore(profiles_dir)
        t0 = datetime.now(UTC)

        async with app_engine.begin() as app_conn:
            details_id = await app_conn.scalar(sa.select(sa.func.min(CompanyDetails.id)))
            d1_id, d1_uuid = (
                await app_conn.execute(
                    sa.select(ModelDeployment.id, ModelDeployment.uuid)
                    .order_by(ModelDeployment.deployed_at.desc(), ModelDeployment.id.desc())
                    .limit(1)
                )
            ).one()
            model_id = await app_conn.scalar(sa.select(Model.id).limit(1))
            v1_id, v1_uuid = (
                await app_conn.execute(
                    sa.select(ModelVersion.id, ModelVersion.version).limit(1)
                )
            ).one()
            assert details_id is not None and model_id is not None

            for idx, amt in enumerate(amounts_v1):
                await _insert_live_amount(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d1_id,
                    created_at=t0 - timedelta(minutes=idx + 1),
                    external_application_id=f"PUB-D1-{idx}",
                    requested_amount=Decimal(f"{amt:.2f}"),
                )

        async with monitor_engine.connect() as mon_conn:
            snap_before_pub = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=20, evaluated_at=t0
            )
            drift_before_pub = await evaluate_window_drift(
                mon_conn, snapshot=snap_before_pub, profile_store=store
            )

        # Publish profile 0.0.2 WITHOUT deploying a model referencing 0.0.2 -> selection unchanged!
        build_profile(
            _write_synthetic_dataset(tmp_path / "datasets", version="0.0.2", amounts=amounts_v2),
            profiles_dir,
        )
        async with monitor_engine.connect() as mon_conn:
            snap_after_pub = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=20, evaluated_at=t0
            )
            drift_after_pub = await evaluate_window_drift(
                mon_conn, snapshot=snap_after_pub, profile_store=store
            )
        assert drift_after_pub.feature_metrics == drift_before_pub.feature_metrics
        assert drift_after_pub.feature_metrics[0].dataset_version == "0.0.1"

        # Register V2 referencing 0.0.2 and deploy D2, score V2-baseline amounts on D2,
        # then roll back to V1 -> D3 and score V1-baseline amounts on D3.
        async with app_engine.begin() as app_conn:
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
                        artifact_hash=b"\x01" * 32,
                        artifact_format="json",
                        training_dataset_version="0.0.2",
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
            for idx, amt in enumerate(amounts_v2):
                await _insert_live_amount(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d2_id,
                    created_at=t0 + timedelta(minutes=2, seconds=idx),
                    external_application_id=f"D2-{idx}",
                    requested_amount=Decimal(f"{amt:.2f}"),
                )

            d3_id, d3_uuid = (
                await app_conn.execute(
                    sa.insert(ModelDeployment)
                    .values(model_version_id=v1_id, deployed_at=t0 + timedelta(minutes=10))
                    .returning(ModelDeployment.id, ModelDeployment.uuid)
                )
            ).one()
            for idx, amt in enumerate(amounts_v1):
                await _insert_live_amount(
                    app_conn,
                    details_id=details_id,
                    deployment_id=d3_id,
                    created_at=t0 + timedelta(minutes=11, seconds=idx),
                    external_application_id=f"D3-{idx}",
                    requested_amount=Decimal(f"{amt:.2f}"),
                )

        t_eval = t0 + timedelta(minutes=15)
        async with monitor_engine.connect() as mon_conn:
            snap_all = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=20, evaluated_at=t_eval
            )
            drift_all = await evaluate_window_drift(
                mon_conn, snapshot=snap_all, profile_store=store
            )

        by_dep = {m.deployment_id: m for m in drift_all.feature_metrics}
        assert set(by_dep.keys()) == {d1_uuid, d2_uuid, d3_uuid}

        assert by_dep[d1_uuid].model_version == v1_uuid
        assert by_dep[d1_uuid].dataset_version == "0.0.1"
        assert by_dep[d1_uuid].psi == pytest.approx(0.0, abs=1e-12)

        assert by_dep[d2_uuid].model_version == v2_uuid
        assert by_dep[d2_uuid].dataset_version == "0.0.2"
        assert by_dep[d2_uuid].psi == pytest.approx(0.0, abs=1e-12)

        # Rollback D3 uses V1 -> 0.0.1 baseline in its own separate window.
        assert by_dep[d3_uuid].model_version == v1_uuid
        assert by_dep[d3_uuid].dataset_version == "0.0.1"
        assert by_dep[d3_uuid].psi == pytest.approx(0.0, abs=1e-12)
        assert by_dep[d3_uuid].ks_statistic == pytest.approx(0.0, abs=1e-12)
    finally:
        await app_engine.dispose()
        await monitor_engine.dispose()
