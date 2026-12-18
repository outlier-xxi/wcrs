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
    Company,
    CompanyDetails,
    Model,
    ModelDeployment,
    ModelVersion,
    Region,
    ScoringResult,
    ScoringSubmission,
    Sector,
)
from src.monitoring.drift import evaluate_window_drift
from src.monitoring.features import FEATURE_DEFINITIONS
from src.monitoring.profiles import ProfileError, ProfileStore, build_profile
from src.monitoring.readiness import evaluate_window_readiness

pytestmark = pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for drift evaluation integration tests",
)

SEEDED_DATASET_DIR = Path("/home/rin/project/nc-wcrs/data/dataset/0.0.1")


def _write_synthetic_dataset(
    root: Path,
    *,
    version: str,
    observations: list[tuple[int, float, float]],
) -> Path:
    """Create a validated synthetic dataset directory with (employees, annual_revenue, requested_amount)."""
    dataset_dir = root / version
    dataset_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "application_id": f"SYN-{i:04d}",
            "employees": employees,
            "annual_revenue": annual_revenue,
            "requested_amount": requested_amount,
        }
        for i, (employees, annual_revenue, requested_amount) in enumerate(observations)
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


async def _insert_company_snapshot(
    conn: AsyncConnection,
    *,
    tax_id: str,
    employees: int,
    annual_revenue: Decimal,
    effective_at: datetime,
    company_id: int | None = None,
) -> tuple[int, int]:
    """Insert a company (if needed) and an append-only company_details snapshot."""
    if company_id is None:
        region_id = await conn.scalar(sa.select(sa.func.min(Region.id)))
        sector_id = await conn.scalar(sa.select(sa.func.min(Sector.id)))
        assert region_id is not None and sector_id is not None
        company_id = await conn.scalar(
            sa.insert(Company)
            .values(
                tax_id=tax_id,
                name=f"Synthetic {tax_id}",
                region_id=region_id,
                sector_id=sector_id,
            )
            .returning(Company.id)
        )
        assert company_id is not None
    details_id = await conn.scalar(
        sa.insert(CompanyDetails)
        .values(
            company_id=company_id,
            effective_at=effective_at,
            employees=employees,
            annual_revenue=annual_revenue,
            currency="EUR",
            source="internal",
        )
        .returning(CompanyDetails.id)
    )
    assert details_id is not None
    return company_id, details_id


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
async def test_five_feature_drift_identical_shifted_out_of_range_and_failures(
    isolated_monitor_database: tuple[sa.URL, sa.URL],
    tmp_path: Path,
) -> None:
    """Verify 5-feature identical, 2/5 shifted (40%), out-of-range, and profile failure paths."""
    app_url, monitor_url = isolated_monitor_database
    app_engine = create_async_engine(app_url)
    monitor_engine = create_async_engine(monitor_url)
    profiles_dir = tmp_path / "profiles"

    try:
        # Build a synthetic 0.0.1 profile with 20 distinct observations across all 5 features.
        base_obs = [
            (i + 2, 100000.0 * ((i % 5) + 1), 1000.0 * (i + 1))
            for i in range(20)
        ]
        ds1 = _write_synthetic_dataset(tmp_path / "datasets", version="0.0.1", observations=base_obs)
        profile_001_path = build_profile(ds1, profiles_dir)

        t0 = datetime.now(UTC)
        async with app_engine.begin() as app_conn:
            d1_id, d1_uuid = (
                await app_conn.execute(
                    sa.select(ModelDeployment.id, ModelDeployment.uuid)
                    .order_by(ModelDeployment.deployed_at.desc(), ModelDeployment.id.desc())
                    .limit(1)
                )
            ).one()
            snapshot_ids: list[int] = []
            for idx, (emp, rev, _) in enumerate(base_obs):
                _, snap_id = await _insert_company_snapshot(
                    app_conn,
                    tax_id=f"B9000{idx:04d}",
                    employees=emp,
                    annual_revenue=Decimal(f"{rev:.2f}"),
                    effective_at=t0 - timedelta(days=1),
                )
                snapshot_ids.append(snap_id)

            # 1. Insert 10 identical observations -> collecting (< 20) emits no drift metrics.
            for idx, (_, _, amount) in enumerate(base_obs[:10]):
                await _insert_live_amount(
                    app_conn,
                    details_id=snapshot_ids[idx],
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
        assert drift_collecting.drifted_feature_shares == ()

        # 2. Complete the remaining 10 identical observations -> all 5 features PSI == 0, KS == 0, share == 0.
        async with app_engine.begin() as app_conn:
            for idx, (_, _, amount) in enumerate(base_obs[10:], start=10):
                await _insert_live_amount(
                    app_conn,
                    details_id=snapshot_ids[idx],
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
        assert len(drift_ident.feature_metrics) == 5
        ident_by_feature = {m.feature: m for m in drift_ident.feature_metrics}
        assert set(ident_by_feature.keys()) == set(FEATURE_DEFINITIONS.keys())
        for feat_metric in drift_ident.feature_metrics:
            assert feat_metric.deployment_id == d1_uuid
            assert feat_metric.dataset_version == "0.0.1"
            assert feat_metric.psi == pytest.approx(0.0, abs=1e-12)
            assert feat_metric.ks_statistic == pytest.approx(0.0, abs=1e-12)
            assert feat_metric.ks_pvalue == pytest.approx(1.0, abs=1e-12)
        assert len(drift_ident.drifted_feature_shares) == 1
        assert drift_ident.drifted_feature_shares[0].deployment_id == d1_uuid
        assert drift_ident.drifted_feature_shares[0].share == pytest.approx(0.0, abs=1e-12)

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
            tmp_path / "datasets_c", version="0.0.1", observations=base_obs
        )
        corrupt_path = build_profile(corrupt_ds, corrupt_dir)
        corrupt_path.write_text("{corrupt", encoding="utf-8")
        async with monitor_engine.connect() as mon_conn:
            with pytest.raises(ProfileError):
                await evaluate_window_drift(
                    mon_conn, snapshot=snap_ident, profile_store=ProfileStore(corrupt_dir)
                )

        # 5. Shift ONLY requested_amount (2 of 5 features: requested_amount and requested_to_revenue) -> 40% share!
        t_two = t0 + timedelta(hours=30)
        async with app_engine.begin() as app_conn:
            for idx, (_, _, amount) in enumerate(base_obs):
                await _insert_live_amount(
                    app_conn,
                    details_id=snapshot_ids[idx],
                    deployment_id=d1_id,
                    created_at=t_two - timedelta(minutes=idx + 1),
                    external_application_id=f"SHIFT2-{idx}",
                    requested_amount=Decimal(f"{amount * 20.0:.2f}"),
                )

        async with monitor_engine.connect() as mon_conn:
            snap_two = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=20, evaluated_at=t_two
            )
            drift_two = await evaluate_window_drift(
                mon_conn, snapshot=snap_two, profile_store=store
            )
        two_by_feat = {m.feature: m for m in drift_two.feature_metrics}
        assert two_by_feat["employees"].psi == pytest.approx(0.0, abs=1e-12)
        assert two_by_feat["annual_revenue"].psi == pytest.approx(0.0, abs=1e-12)
        assert two_by_feat["revenue_per_employee"].psi == pytest.approx(0.0, abs=1e-12)
        assert two_by_feat["requested_amount"].psi > 0.25
        assert two_by_feat["requested_to_revenue"].psi > 0.25
        assert len(drift_two.drifted_feature_shares) == 1
        assert drift_two.drifted_feature_shares[0].share == pytest.approx(0.4, abs=1e-12)

        # 6. Shifted + out-of-range amounts (below min 1000 & above max 20000, leaving empty middle bins).
        t1 = t0 + timedelta(hours=60)
        async with app_engine.begin() as app_conn:
            for idx in range(10):
                await _insert_live_amount(
                    app_conn,
                    details_id=snapshot_ids[idx],
                    deployment_id=d1_id,
                    created_at=t1 - timedelta(minutes=idx + 1),
                    external_application_id=f"OOR-LOW-{idx}",
                    requested_amount=Decimal(f"{10.0 * (idx + 1):.2f}"),
                )
                await _insert_live_amount(
                    app_conn,
                    details_id=snapshot_ids[idx + 10],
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
        assert len(drift_oor.feature_metrics) == 5
        oor_by_feat = {m.feature: m for m in drift_oor.feature_metrics}
        m_oor = oor_by_feat["requested_amount"]
        assert m_oor.psi > 0.25
        assert m_oor.ks_statistic >= 0.5
        assert m_oor.ks_pvalue < 0.05
    finally:
        await app_engine.dispose()
        await monitor_engine.dispose()


@pytest.mark.anyio
async def test_exact_company_details_snapshot_join_ignores_newer_snapshots(
    isolated_monitor_database: tuple[sa.URL, sa.URL],
    tmp_path: Path,
) -> None:
    """Appending a newer company_details snapshot must not alter historical feature drift."""
    app_url, monitor_url = isolated_monitor_database
    app_engine = create_async_engine(app_url)
    monitor_engine = create_async_engine(monitor_url)
    profiles_dir = tmp_path / "profiles"

    try:
        base_obs = [(i + 2, 100000.0 * ((i % 5) + 1), 1000.0 * (i + 1)) for i in range(20)]
        build_profile(
            _write_synthetic_dataset(tmp_path / "datasets", version="0.0.1", observations=base_obs),
            profiles_dir,
        )
        store = ProfileStore(profiles_dir)
        t0 = datetime.now(UTC)

        async with app_engine.begin() as app_conn:
            d1_id = await app_conn.scalar(
                sa.select(ModelDeployment.id)
                .order_by(ModelDeployment.deployed_at.desc(), ModelDeployment.id.desc())
                .limit(1)
            )
            assert d1_id is not None
            company_snaps: list[tuple[int, int]] = []
            for idx, (emp, rev, amt) in enumerate(base_obs):
                comp_id, snap1_id = await _insert_company_snapshot(
                    app_conn,
                    tax_id=f"B7700{idx:04d}",
                    employees=emp,
                    annual_revenue=Decimal(f"{rev:.2f}"),
                    effective_at=t0 - timedelta(days=2),
                )
                company_snaps.append((comp_id, snap1_id))
                await _insert_live_amount(
                    app_conn,
                    details_id=snap1_id,
                    deployment_id=d1_id,
                    created_at=t0 - timedelta(minutes=idx + 1),
                    external_application_id=f"SNAP-HIST-{idx}",
                    requested_amount=Decimal(f"{amt:.2f}"),
                )

        async with monitor_engine.connect() as mon_conn:
            snap_before = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=20, evaluated_at=t0
            )
            drift_before = await evaluate_window_drift(
                mon_conn, snapshot=snap_before, profile_store=store
            )
        assert len(drift_before.feature_metrics) == 5
        assert all(m.psi == pytest.approx(0.0, abs=1e-12) for m in drift_before.feature_metrics)
        assert drift_before.drifted_feature_shares[0].share == pytest.approx(0.0, abs=1e-12)

        # Append newer company_details snapshots with huge employee & revenue changes for every company.
        async with app_engine.begin() as app_conn:
            for idx, (comp_id, _) in enumerate(company_snaps):
                await _insert_company_snapshot(
                    app_conn,
                    company_id=comp_id,
                    tax_id=f"B7700{idx:04d}",
                    employees=9999,
                    annual_revenue=Decimal("999999999.00"),
                    effective_at=t0 + timedelta(hours=1),
                )

        async with monitor_engine.connect() as mon_conn:
            snap_after = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=20, evaluated_at=t0
            )
            drift_after = await evaluate_window_drift(
                mon_conn, snapshot=snap_after, profile_store=store
            )
        assert drift_after.feature_metrics == drift_before.feature_metrics
        assert drift_after.drifted_feature_shares == drift_before.drifted_feature_shares
    finally:
        await app_engine.dispose()
        await monitor_engine.dispose()


@pytest.mark.anyio
async def test_drifted_feature_share_suppressed_when_any_feature_cannot_be_evaluated(
    isolated_monitor_database: tuple[sa.URL, sa.URL],
    tmp_path: Path,
) -> None:
    """Suppress drifted_feature_share when any of the 5 features fails live evaluation."""
    app_url, monitor_url = isolated_monitor_database
    app_engine = create_async_engine(app_url)
    monitor_engine = create_async_engine(monitor_url)
    profiles_dir = tmp_path / "profiles"

    try:
        base_obs = [(i + 2, 100000.0 * ((i % 5) + 1), 1000.0 * (i + 1)) for i in range(20)]
        build_profile(
            _write_synthetic_dataset(tmp_path / "datasets", version="0.0.1", observations=base_obs),
            profiles_dir,
        )
        store = ProfileStore(profiles_dir)
        t0 = datetime.now(UTC)

        async with app_engine.begin() as app_conn:
            d1_id = await app_conn.scalar(
                sa.select(ModelDeployment.id)
                .order_by(ModelDeployment.deployed_at.desc(), ModelDeployment.id.desc())
                .limit(1)
            )
            assert d1_id is not None
            for idx, (emp, _, amt) in enumerate(base_obs):
                # Record non-positive annual_revenue=0.00 on one snapshot -> annual_revenue,
                # revenue_per_employee, and requested_to_revenue cannot be evaluated.
                rev = Decimal("0.00") if idx == 0 else Decimal(f"{100000.0 * (idx + 1):.2f}")
                _, snap_id = await _insert_company_snapshot(
                    app_conn,
                    tax_id=f"B8800{idx:04d}",
                    employees=emp,
                    annual_revenue=rev,
                    effective_at=t0 - timedelta(days=1),
                )
                await _insert_live_amount(
                    app_conn,
                    details_id=snap_id,
                    deployment_id=d1_id,
                    created_at=t0 - timedelta(minutes=idx + 1),
                    external_application_id=f"BADREV-{idx}",
                    requested_amount=Decimal(f"{amt * 20.0:.2f}"),
                )

        async with monitor_engine.connect() as mon_conn:
            snap_ready = await evaluate_window_readiness(
                mon_conn, window=timedelta(hours=24), min_samples=20, evaluated_at=t0
            )
            drift = await evaluate_window_drift(
                mon_conn, snapshot=snap_ready, profile_store=store
            )

        evaluated_features = {m.feature for m in drift.feature_metrics}
        assert evaluated_features == {"requested_amount", "employees"}
        assert drift.drifted_feature_shares == ()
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
        obs_v1 = [(i + 2, 100000.0 * (i + 1), 1000.0 * (i + 1)) for i in range(20)]
        obs_v2 = [(i + 20, 500000.0 * (i + 1), 50000.0 * (i + 1)) for i in range(20)]
        build_profile(
            _write_synthetic_dataset(tmp_path / "datasets", version="0.0.1", observations=obs_v1),
            profiles_dir,
        )
        store = ProfileStore(profiles_dir)
        t0 = datetime.now(UTC)

        async with app_engine.begin() as app_conn:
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
            assert model_id is not None

            snaps_v1: list[int] = []
            for idx, (emp, rev, amt) in enumerate(obs_v1):
                _, snap_id = await _insert_company_snapshot(
                    app_conn,
                    tax_id=f"B6100{idx:04d}",
                    employees=emp,
                    annual_revenue=Decimal(f"{rev:.2f}"),
                    effective_at=t0 - timedelta(days=1),
                )
                snaps_v1.append(snap_id)
                await _insert_live_amount(
                    app_conn,
                    details_id=snap_id,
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
            _write_synthetic_dataset(tmp_path / "datasets", version="0.0.2", observations=obs_v2),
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

        # Register V2 referencing 0.0.2 and deploy D2, score V2-baseline obs on D2,
        # then roll back to V1 -> D3 and score V1-baseline obs on D3.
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
            for idx, (emp, rev, amt) in enumerate(obs_v2):
                _, snap_v2 = await _insert_company_snapshot(
                    app_conn,
                    tax_id=f"B6200{idx:04d}",
                    employees=emp,
                    annual_revenue=Decimal(f"{rev:.2f}"),
                    effective_at=t0 - timedelta(days=1),
                )
                await _insert_live_amount(
                    app_conn,
                    details_id=snap_v2,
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
            for idx, (_, _, amt) in enumerate(obs_v1):
                await _insert_live_amount(
                    app_conn,
                    details_id=snaps_v1[idx],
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

        assert len(drift_all.feature_metrics) == 15
        by_dep_feat = {(m.deployment_id, m.feature): m for m in drift_all.feature_metrics}
        shares_by_dep = {s.deployment_id: s for s in drift_all.drifted_feature_shares}
        assert set(shares_by_dep.keys()) == {d1_uuid, d2_uuid, d3_uuid}

        for dep_uuid, ver_uuid, ds_ver in (
            (d1_uuid, v1_uuid, "0.0.1"),
            (d2_uuid, v2_uuid, "0.0.2"),
            (d3_uuid, v1_uuid, "0.0.1"),
        ):
            assert shares_by_dep[dep_uuid].model_version == ver_uuid
            assert shares_by_dep[dep_uuid].dataset_version == ds_ver
            assert shares_by_dep[dep_uuid].share == pytest.approx(0.0, abs=1e-12)
            for feature_name in FEATURE_DEFINITIONS:
                metric = by_dep_feat[(dep_uuid, feature_name)]
                assert metric.model_version == ver_uuid
                assert metric.dataset_version == ds_ver
                assert metric.psi == pytest.approx(0.0, abs=1e-12)
                assert metric.ks_statistic == pytest.approx(0.0, abs=1e-12)
    finally:
        await app_engine.dispose()
        await monitor_engine.dispose()
