"""Unit and PostgreSQL integration tests for the drift monitor HTTP service."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from typing import Self
from uuid import uuid7

import httpx
import pytest
import sqlalchemy as sa
from prometheus_client import CONTENT_TYPE_LATEST
from prometheus_client.parser import text_string_to_metric_families
from pydantic import SecretStr

from src.api.app import create_app
from src.common.settings import MonitorSettings, Settings
from src.monitoring.app import create_monitor_app
from src.monitoring.drift import (
    DriftedFeatureShareMetric,
    DriftSnapshot,
    FeatureDriftMetric,
)
from src.monitoring.features import FEATURE_DEFINITIONS
from src.monitoring.predictions import PredictionDriftMetric
from src.monitoring.profiles import ProfileError
from src.monitoring.readiness import (
    DeploymentReadiness,
    ReadinessSnapshot,
    ReadinessState,
)

SEEDED_VERSION_UUID = "01a28607-4fe5-7155-bc94-3bc911114feb"


def _monitor_settings(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> MonitorSettings:
    """Build isolated MonitorSettings without reading .env."""
    monkeypatch.setenv("MONITOR_PASSWORD", "super-secret-monitor-pw")
    return MonitorSettings(_env_file=None, **overrides)


def _isolated_monitor_settings(url: sa.URL, **overrides: object) -> MonitorSettings:
    """Build MonitorSettings from a disposable PostgreSQL URL."""
    assert url.host and url.port and url.database and url.username and url.password
    return MonitorSettings(
        _env_file=None,
        db_host=url.host,
        db_port=url.port,
        db_name=url.database,
        db_user=url.username,
        db_password=SecretStr(url.password),
        **overrides,
    )


def _isolated_app_settings(url: sa.URL, **overrides: object) -> Settings:
    """Build Service API Settings from a disposable PostgreSQL URL."""
    assert url.host and url.port and url.database and url.username and url.password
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
    """Parse Prometheus text exposition into metric_name -> [(labels, value)]."""
    parsed: dict[str, list[tuple[dict[str, str], float]]] = {}
    for family in text_string_to_metric_families(body):
        for sample in family.samples:
            parsed.setdefault(sample.name, []).append((dict(sample.labels), sample.value))
    return parsed


def _sample_value(
    metrics: dict[str, list[tuple[dict[str, str], float]]],
    name: str,
    **labels: str,
) -> float | None:
    """Return the sample value matching exact labels or None when absent."""
    for sample_labels, value in metrics.get(name, []):
        if sample_labels == labels:
            return value
    return None


@pytest.mark.anyio
async def test_monitor_scrapes_never_query_db_and_track_state_transitions(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Serve cached metrics without querying DB on scrape and track empty/collecting/ready."""
    dep_id = uuid7()
    ver_id = uuid7()
    now = datetime.now(UTC)

    snapshots: list[ReadinessSnapshot | Exception] = [
        ReadinessSnapshot(
            evaluated_at=now,
            window_start=now - timedelta(hours=24),
            min_samples=5,
            deployments=(
                DeploymentReadiness(
                    deployment_id=dep_id,
                    model_version=ver_id,
                    observation_count=0,
                    min_samples=5,
                    state=ReadinessState.EMPTY,
                    is_ready=False,
                    is_active=True,
                ),
            ),
        ),
        ReadinessSnapshot(
            evaluated_at=now,
            window_start=now - timedelta(hours=24),
            min_samples=5,
            deployments=(
                DeploymentReadiness(
                    deployment_id=dep_id,
                    model_version=ver_id,
                    observation_count=3,
                    min_samples=5,
                    state=ReadinessState.COLLECTING,
                    is_ready=False,
                    is_active=True,
                ),
            ),
        ),
        ReadinessSnapshot(
            evaluated_at=now,
            window_start=now - timedelta(hours=24),
            min_samples=5,
            deployments=(
                DeploymentReadiness(
                    deployment_id=dep_id,
                    model_version=ver_id,
                    observation_count=5,
                    min_samples=5,
                    state=ReadinessState.READY,
                    is_ready=True,
                    is_active=True,
                ),
            ),
        ),
        ReadinessSnapshot(
            evaluated_at=now,
            window_start=now - timedelta(hours=24),
            min_samples=5,
            deployments=(
                DeploymentReadiness(
                    deployment_id=dep_id,
                    model_version=ver_id,
                    observation_count=6,
                    min_samples=5,
                    state=ReadinessState.READY,
                    is_ready=True,
                    is_active=True,
                ),
            ),
        ),
        RuntimeError("simulated database read failure"),
    ]
    eval_calls = 0

    class DummyConn:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class DummyEngine:
        def connect(self) -> DummyConn:
            return DummyConn()

        async def dispose(self) -> None:
            return None

    async def fake_eval(
        conn: object, *, window: timedelta, min_samples: int, evaluated_at: object = None
    ) -> ReadinessSnapshot:
        nonlocal eval_calls
        del conn, window, min_samples, evaluated_at
        idx = min(eval_calls, len(snapshots) - 1)
        eval_calls += 1
        item = snapshots[idx]
        if isinstance(item, Exception):
            raise item
        return item

    async def fake_drift(
        conn: object,
        *,
        snapshot: ReadinessSnapshot,
        profile_store: object,
        psi_warning_threshold: float = 0.10,
    ) -> DriftSnapshot:
        del conn, profile_store, psi_warning_threshold
        ready = [d for d in snapshot.deployments if d.is_ready]
        if not ready:
            return DriftSnapshot(
                readiness=snapshot,
                feature_metrics=(),
                drifted_feature_shares=(),
            )
        if eval_calls == 3:
            # Ready cycle 1: all 5 features evaluated, 2 flagged (>= 0.10) -> 0.4 share.
            return DriftSnapshot(
                readiness=snapshot,
                feature_metrics=tuple(
                    FeatureDriftMetric(
                        deployment_id=d.deployment_id,
                        model_version=d.model_version,
                        dataset_version="0.0.1",
                        feature=feature_name,
                        psi=0.30 if feature_name == "requested_amount" else (0.10 if feature_name == "requested_to_revenue" else 0.02),
                        ks_statistic=0.25,
                        ks_pvalue=0.04,
                    )
                    for d in ready
                    for feature_name in FEATURE_DEFINITIONS
                ),
                drifted_feature_shares=tuple(
                    DriftedFeatureShareMetric(
                        deployment_id=d.deployment_id,
                        model_version=d.model_version,
                        dataset_version="0.0.1",
                        share=0.4,
                    )
                    for d in ready
                ),
            )
        # Ready cycle 2: partial feature failure suppresses drifted_feature_shares.
        return DriftSnapshot(
            readiness=snapshot,
            feature_metrics=tuple(
                FeatureDriftMetric(
                    deployment_id=d.deployment_id,
                    model_version=d.model_version,
                    dataset_version="0.0.1",
                    feature="requested_amount",
                    psi=0.12,
                    ks_statistic=0.25,
                    ks_pvalue=0.04,
                )
                for d in ready
            ),
            drifted_feature_shares=(),
        )

    async def fake_prediction_drift(
        conn: object, *, snapshot: ReadinessSnapshot, baseline_store: object
    ) -> tuple[PredictionDriftMetric, ...]:
        del conn, baseline_store
        ready = [d for d in snapshot.deployments if d.is_ready]
        return tuple(
            PredictionDriftMetric(
                deployment_id=d.deployment_id,
                model_version=d.model_version,
                dataset_version="0.0.1",
                observation_count=d.observation_count,
                high_risk_count=1,
                live_high_risk_share=0.20,
                baseline_available=True,
                baseline_high_risk_share=0.0,
                high_risk_share_change_pp=20.0,
            )
            for d in ready
        )

    monkeypatch.setattr("src.monitoring.app.create_db_engine", lambda _s: DummyEngine())
    monkeypatch.setattr("src.monitoring.app.evaluate_window_readiness", fake_eval)
    monkeypatch.setattr("src.monitoring.app.evaluate_window_drift", fake_drift)
    monkeypatch.setattr("src.monitoring.app.evaluate_prediction_drift", fake_prediction_drift)

    app = create_monitor_app(
        _monitor_settings(
            monkeypatch,
            monitor_interval_seconds=60.0,
            monitor_window_hours=24.0,
            monitor_min_samples=5,
        )
    )
    app_other = create_monitor_app(
        _monitor_settings(monkeypatch, monitor_interval_seconds=60.0)
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        assert eval_calls == 1
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 200

        # Multiple /metrics scrapes must NOT trigger additional DB evaluations.
        for _ in range(3):
            resp = await client.get("/metrics")
            assert resp.status_code == 200
            assert resp.headers["content-type"] == CONTENT_TYPE_LATEST
        assert eval_calls == 1

        # Isolated CollectorRegistry on app_other has zero evaluations.
        other_metrics = _parse_metrics(app_other.state.metrics.render_latest().decode())
        assert _sample_value(other_metrics, "wcrs_monitor_evaluation_status") == 0.0
        assert _sample_value(other_metrics, "wcrs_monitor_last_success_timestamp_seconds") == 0.0

        m1 = _parse_metrics((await client.get("/metrics")).text)
        assert _sample_value(m1, "wcrs_monitor_evaluation_status") == 1.0
        assert _sample_value(m1, "wcrs_monitor_evaluations_total", status="success") == 1.0
        first_ts = _sample_value(m1, "wcrs_monitor_last_success_timestamp_seconds")
        assert first_ts is not None and first_ts > 0
        assert _sample_value(m1, "wcrs_monitor_min_samples") == 5.0
        assert _sample_value(m1, "wcrs_monitor_window_seconds") == 86400.0
        assert _sample_value(m1, "wcrs_monitor_evaluation_interval_seconds") == 60.0
        assert _sample_value(m1, "wcrs_monitor_psi_warning_threshold") == pytest.approx(0.10)
        assert _sample_value(m1, "wcrs_monitor_psi_high_threshold") == pytest.approx(0.25)
        labels = {"deployment_id": str(dep_id), "model_version": str(ver_id)}
        assert _sample_value(m1, "wcrs_monitor_window_observations", **labels) == 0.0
        assert _sample_value(m1, "wcrs_monitor_window_ready", **labels) == 0.0
        assert _sample_value(m1, "wcrs_monitor_deployment_active", **labels) == 1.0
        assert _sample_value(m1, "wcrs_monitor_window_state", **labels, state="empty") == 1.0
        assert _sample_value(m1, "wcrs_monitor_window_state", **labels, state="collecting") == 0.0
        assert _sample_value(m1, "wcrs_monitor_window_state", **labels, state="ready") == 0.0

        # Drive cycle 2 -> collecting.
        from src.monitoring.app import evaluate_once

        assert await evaluate_once(app) is True
        m2 = _parse_metrics((await client.get("/metrics")).text)
        assert _sample_value(m2, "wcrs_monitor_window_observations", **labels) == 3.0
        assert _sample_value(m2, "wcrs_monitor_window_ready", **labels) == 0.0
        assert _sample_value(m2, "wcrs_monitor_window_state", **labels, state="empty") == 0.0
        assert _sample_value(m2, "wcrs_monitor_window_state", **labels, state="collecting") == 1.0
        assert _sample_value(m2, "wcrs_monitor_window_state", **labels, state="ready") == 0.0

        # Drive cycle 3 -> ready (all 5 features, drifted share = 0.4).
        assert await evaluate_once(app) is True
        m3 = _parse_metrics((await client.get("/metrics")).text)
        assert _sample_value(m3, "wcrs_monitor_window_observations", **labels) == 5.0
        assert _sample_value(m3, "wcrs_monitor_window_ready", **labels) == 1.0
        assert _sample_value(m3, "wcrs_monitor_window_state", **labels, state="empty") == 0.0
        assert _sample_value(m3, "wcrs_monitor_window_state", **labels, state="collecting") == 0.0
        assert _sample_value(m3, "wcrs_monitor_window_state", **labels, state="ready") == 1.0
        share_labels = {**labels, "dataset_version": "0.0.1"}
        assert _sample_value(m2, "wcrs_monitor_drifted_features_share", **share_labels) is None
        assert _sample_value(m3, "wcrs_monitor_drifted_features_share", **share_labels) == pytest.approx(0.4)
        drift_labels = {**share_labels, "feature": "requested_amount"}
        assert _sample_value(m2, "wcrs_monitor_feature_psi", **drift_labels) is None
        assert _sample_value(m3, "wcrs_monitor_feature_psi", **drift_labels) == pytest.approx(0.30)
        assert _sample_value(
            m3, "wcrs_monitor_feature_ks_statistic", **drift_labels
        ) == pytest.approx(0.25)
        assert _sample_value(
            m3, "wcrs_monitor_feature_ks_pvalue", **drift_labels
        ) == pytest.approx(0.04)
        pred_labels = {**labels, "dataset_version": "0.0.1"}
        assert _sample_value(m2, "wcrs_monitor_prediction_high_risk_live_share", **pred_labels) is None
        assert _sample_value(m2, "wcrs_monitor_prediction_baseline_available", **pred_labels) is None
        assert _sample_value(
            m3, "wcrs_monitor_prediction_high_risk_live_share", **pred_labels
        ) == pytest.approx(0.20)
        assert (
            _sample_value(m3, "wcrs_monitor_prediction_baseline_available", **pred_labels)
            == 1.0
        )
        assert (
            _sample_value(m3, "wcrs_monitor_prediction_high_risk_baseline_share", **pred_labels)
            == 0.0
        )
        assert _sample_value(
            m3, "wcrs_monitor_prediction_high_risk_share_change_pp", **pred_labels
        ) == pytest.approx(20.0)
        ready_ts = _sample_value(m3, "wcrs_monitor_last_success_timestamp_seconds")
        assert ready_ts is not None and ready_ts >= first_ts

        # Drive cycle 4 -> ready with suppressed drifted_feature_shares clears previous share.
        assert await evaluate_once(app) is True
        m3_suppressed = _parse_metrics((await client.get("/metrics")).text)
        assert _sample_value(m3_suppressed, "wcrs_monitor_window_observations", **labels) == 6.0
        assert (
            _sample_value(m3_suppressed, "wcrs_monitor_drifted_features_share", **share_labels)
            is None
        )
        ready_ts = _sample_value(m3_suppressed, "wcrs_monitor_last_success_timestamp_seconds")

        # Drive cycle 5 -> failure keeps cached counts and last_success_timestamp, sets status=0.
        assert await evaluate_once(app) is False
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 503
        m4 = _parse_metrics((await client.get("/metrics")).text)
        assert _sample_value(m4, "wcrs_monitor_evaluation_status") == 0.0
        assert _sample_value(m4, "wcrs_monitor_evaluations_total", status="error") == 1.0
        assert _sample_value(m4, "wcrs_monitor_last_success_timestamp_seconds") == ready_ts
        assert _sample_value(m4, "wcrs_monitor_window_observations", **labels) == 6.0

    # Verify structured logging metadata and secret redaction.
    captured = capsys.readouterr()
    assert "super-secret-monitor-pw" not in captured.out
    assert "simulated database read failure" not in captured.out
    records = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    assert any(
        r.get("service") == "wcrs-monitor" and r.get("event") == "monitor_evaluation_succeeded"
        for r in records
    )
    assert any(
        r.get("service") == "wcrs-monitor"
        and r.get("event") == "monitor_evaluation_failed"
        and r.get("exception_type") == "RuntimeError"
        for r in records
    )


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for drift monitor service integration test",
)
@pytest.mark.anyio
async def test_monitor_service_postgres_end_to_end_and_api_independence(
    isolated_monitor_database: tuple[sa.URL, sa.URL],
) -> None:
    """Run monitor with wcrs_monitor role alongside API, and verify stopping monitor keeps API up."""
    app_url, monitor_url = isolated_monitor_database
    api_app = create_app(_isolated_app_settings(app_url))
    monitor_app = create_monitor_app(
        _isolated_monitor_settings(
            monitor_url,
            monitor_interval_seconds=0.05,
            monitor_window_hours=24.0,
            monitor_min_samples=2,
        )
    )

    async with (
        api_app.router.lifespan_context(api_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app), base_url="http://api-test"
        ) as api_client,
    ):
        active_dep_id = (
            await api_client.get("/api/v1/scoring/model-deployments/active")
        ).json()["deployment_id"]
        labels = {"deployment_id": active_dep_id, "model_version": SEEDED_VERSION_UUID}

        async with (
            monitor_app.router.lifespan_context(monitor_app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=monitor_app),
                base_url="http://monitor-test",
            ) as mon_client,
        ):
            # Startup evaluation shows empty active deployment.
            m_empty = _parse_metrics((await mon_client.get("/metrics")).text)
            assert _sample_value(m_empty, "wcrs_monitor_evaluation_status") == 1.0
            assert _sample_value(m_empty, "wcrs_monitor_window_observations", **labels) == 0.0
            assert (
                _sample_value(m_empty, "wcrs_monitor_window_state", **labels, state="empty")
                == 1.0
            )

            # Submit 1 live request -> monitor background loop observes collecting.
            company_id = (
                await api_client.post(
                    "/api/v1/business/companies",
                    json={
                        "tax_id": "B22223333",
                        "name": "Live Monitor Integration SL",
                        "ine_community_code": "13",
                        "nace_code": "K",
                    },
                )
            ).json()["company_id"]
            await api_client.post(
                f"/api/v1/business/companies/{company_id}/details",
                json={
                    "effective_at": "2026-01-01T00:00:00Z",
                    "employees": 15,
                    "annual_revenue": "900000.00",
                    "currency": "EUR",
                },
            )
            sub_payload = {
                "source_system": "legacy_crm",
                "external_application_id": "MON-APP-1",
                "company_id": company_id,
                "requested_amount": "50000.00",
                "currency": "EUR",
            }
            assert (
                await api_client.post(
                    "/api/v1/business/scoring-submissions",
                    headers={"Idempotency-Key": str(uuid7())},
                    json=sub_payload,
                )
            ).status_code == 201

            for _ in range(40):
                m_curr = _parse_metrics((await mon_client.get("/metrics")).text)
                if _sample_value(m_curr, "wcrs_monitor_window_observations", **labels) == 1.0:
                    break
                await asyncio.sleep(0.03)
            else:
                pytest.fail("Monitor loop did not observe collecting state")
            assert (
                _sample_value(m_curr, "wcrs_monitor_window_state", **labels, state="collecting")
                == 1.0
            )

            # Submit 2nd live request -> monitor observes ready (>= 2).
            assert (
                await api_client.post(
                    "/api/v1/business/scoring-submissions",
                    headers={"Idempotency-Key": str(uuid7())},
                    json=sub_payload,
                )
            ).status_code == 201

            for _ in range(40):
                m_ready = _parse_metrics((await mon_client.get("/metrics")).text)
                if _sample_value(m_ready, "wcrs_monitor_window_observations", **labels) == 2.0:
                    break
                await asyncio.sleep(0.03)
            else:
                pytest.fail("Monitor loop did not observe ready state")
            assert _sample_value(m_ready, "wcrs_monitor_window_ready", **labels) == 1.0
            assert (
                _sample_value(m_ready, "wcrs_monitor_window_state", **labels, state="ready")
                == 1.0
            )
            share_labels = {**labels, "dataset_version": "0.0.1"}
            assert _sample_value(m_curr, "wcrs_monitor_drifted_features_share", **share_labels) is None
            share_val = _sample_value(m_ready, "wcrs_monitor_drifted_features_share", **share_labels)
            assert share_val is not None and 0.0 <= share_val <= 1.0
            for feature_name in FEATURE_DEFINITIONS:
                drift_labels = {
                    **share_labels,
                    "feature": feature_name,
                }
                assert _sample_value(m_curr, "wcrs_monitor_feature_psi", **drift_labels) is None
                psi_val = _sample_value(m_ready, "wcrs_monitor_feature_psi", **drift_labels)
                ks_stat = _sample_value(
                    m_ready, "wcrs_monitor_feature_ks_statistic", **drift_labels
                )
                ks_pval = _sample_value(
                    m_ready, "wcrs_monitor_feature_ks_pvalue", **drift_labels
                )
                assert psi_val is not None and psi_val >= 0.0
                assert ks_stat is not None and 0.0 <= ks_stat <= 1.0
                assert ks_pval is not None and 0.0 <= ks_pval <= 1.0
            pred_labels = {**labels, "dataset_version": "0.0.1"}
            assert _sample_value(
                m_ready, "wcrs_monitor_prediction_baseline_available", **pred_labels
            ) == 1.0
            assert (
                _sample_value(
                    m_ready, "wcrs_monitor_prediction_high_risk_baseline_share", **pred_labels
                )
                == 0.0
            )
            live_share = _sample_value(
                m_ready, "wcrs_monitor_prediction_high_risk_live_share", **pred_labels
            )
            change_pp = _sample_value(
                m_ready, "wcrs_monitor_prediction_high_risk_share_change_pp", **pred_labels
            )
            assert live_share is not None and 0.0 <= live_share <= 1.0
            assert change_pp == pytest.approx(live_share * 100.0)

        # Monitor is now stopped -> live scoring API continues serving without error.
        assert (await api_client.get("/health/ready")).status_code == 200
        post_stop = await api_client.post(
            "/api/v1/business/scoring-submissions",
            headers={"Idempotency-Key": str(uuid7())},
            json=sub_payload,
        )
        assert post_stop.status_code == 201


def test_monitor_entrypoint_configures_single_worker_without_access_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configure Granian in src.monitoring.__main__ with 1 worker and disabled access logs."""
    import src.monitoring.__main__ as monitor_main

    captured: dict[str, object] = {}

    class FakeGranian:
        def __init__(self, target: str, **kwargs: object) -> None:
            captured["target"] = target
            captured.update(kwargs)

        def serve(self) -> None:
            return None

    monkeypatch.setenv("MONITOR_PASSWORD", "monitor-secret")
    monkeypatch.setenv("MONITOR_HOST", "0.0.0.0")
    monkeypatch.setenv("MONITOR_PORT", "8011")
    monkeypatch.setattr(monitor_main, "Granian", FakeGranian)
    monitor_main.main()

    assert captured["target"] == "src.monitoring.app:create_monitor_app"
    assert captured["address"] == "0.0.0.0"
    assert captured["port"] == 8011
    assert captured["workers"] == 1
    assert captured["factory"] is True
    assert captured["log_access"] is False


@pytest.mark.anyio
async def test_monitor_service_reports_missing_profile_as_evaluation_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: os.PathLike[str],
) -> None:
    """Fail evaluation and mark /health/ready 503 when a referenced profile is missing."""
    from pathlib import Path

    dep_id = uuid7()
    ver_id = uuid7()
    now = datetime.now(UTC)

    class DummyConn:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class DummyEngine:
        def connect(self) -> DummyConn:
            return DummyConn()

        async def dispose(self) -> None:
            return None

    async def fake_readiness(
        conn: object, *, window: timedelta, min_samples: int, evaluated_at: object = None
    ) -> ReadinessSnapshot:
        del conn, window, min_samples, evaluated_at
        return ReadinessSnapshot(
            evaluated_at=now,
            window_start=now - timedelta(hours=24),
            min_samples=5,
            deployments=(
                DeploymentReadiness(
                    deployment_id=dep_id,
                    model_version=ver_id,
                    observation_count=0,
                    min_samples=5,
                    state=ReadinessState.EMPTY,
                    is_ready=False,
                    is_active=True,
                    training_dataset_version="9.9.9",
                ),
            ),
        )

    monkeypatch.setattr("src.monitoring.app.create_db_engine", lambda _s: DummyEngine())
    monkeypatch.setattr("src.monitoring.app.evaluate_window_readiness", fake_readiness)

    empty_profiles_dir = Path(tmp_path) / "empty_profiles"
    empty_profiles_dir.mkdir(parents=True, exist_ok=True)
    app = create_monitor_app(
        _monitor_settings(
            monkeypatch,
            monitor_interval_seconds=60.0,
            monitor_profiles_dir=empty_profiles_dir,
        )
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        assert app.state.evaluation_ok is False
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 503
        metrics = _parse_metrics((await client.get("/metrics")).text)
        assert _sample_value(metrics, "wcrs_monitor_evaluation_status") == 0.0
        assert _sample_value(metrics, "wcrs_monitor_evaluations_total", status="error") == 1.0
        assert ProfileError.__name__ == "ProfileError"


@pytest.mark.anyio
async def test_monitor_service_distinguishes_unavailable_baseline_from_measured_zero_and_fails_on_tampered(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: os.PathLike[str],
) -> None:
    """Emit baseline_available=0 without baseline/change series when absent; fail on tampered file."""
    from pathlib import Path

    from src.monitoring.app import evaluate_once
    from src.monitoring.baselines import BaselineError

    dep_zero = uuid7()
    ver_zero = uuid7()
    dep_missing = uuid7()
    ver_missing = uuid7()
    now = datetime.now(UTC)

    class DummyConn:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class DummyEngine:
        def connect(self) -> DummyConn:
            return DummyConn()

        async def dispose(self) -> None:
            return None

    async def fake_readiness(
        conn: object, *, window: timedelta, min_samples: int, evaluated_at: object = None
    ) -> ReadinessSnapshot:
        del conn, window, min_samples, evaluated_at
        return ReadinessSnapshot(
            evaluated_at=now,
            window_start=now - timedelta(hours=24),
            min_samples=5,
            deployments=(
                DeploymentReadiness(
                    deployment_id=dep_zero,
                    model_version=ver_zero,
                    observation_count=5,
                    min_samples=5,
                    state=ReadinessState.READY,
                    is_ready=True,
                    is_active=False,
                    training_dataset_version="0.0.1",
                ),
                DeploymentReadiness(
                    deployment_id=dep_missing,
                    model_version=ver_missing,
                    observation_count=5,
                    min_samples=5,
                    state=ReadinessState.READY,
                    is_ready=True,
                    is_active=True,
                    training_dataset_version="0.0.1",
                ),
            ),
        )

    async def fake_drift(
        conn: object,
        *,
        snapshot: ReadinessSnapshot,
        profile_store: object,
        psi_warning_threshold: float = 0.10,
    ) -> DriftSnapshot:
        del conn, profile_store, psi_warning_threshold
        return DriftSnapshot(readiness=snapshot, feature_metrics=(), drifted_feature_shares=())

    raise_tampered = False

    async def fake_pred(
        conn: object, *, snapshot: ReadinessSnapshot, baseline_store: object
    ) -> tuple[PredictionDriftMetric, ...]:
        del conn, snapshot, baseline_store
        if raise_tampered:
            raise BaselineError("Tampered baseline checksum mismatch")
        return (
            PredictionDriftMetric(
                deployment_id=dep_zero,
                model_version=ver_zero,
                dataset_version="0.0.1",
                observation_count=5,
                high_risk_count=1,
                live_high_risk_share=0.20,
                baseline_available=True,
                baseline_high_risk_share=0.0,
                high_risk_share_change_pp=20.0,
            ),
            PredictionDriftMetric(
                deployment_id=dep_missing,
                model_version=ver_missing,
                dataset_version="0.0.1",
                observation_count=5,
                high_risk_count=1,
                live_high_risk_share=0.20,
                baseline_available=False,
            ),
        )

    monkeypatch.setattr("src.monitoring.app.create_db_engine", lambda _s: DummyEngine())
    monkeypatch.setattr("src.monitoring.app.evaluate_window_readiness", fake_readiness)
    monkeypatch.setattr("src.monitoring.app.evaluate_window_drift", fake_drift)
    monkeypatch.setattr("src.monitoring.app.evaluate_prediction_drift", fake_pred)

    app = create_monitor_app(
        _monitor_settings(
            monkeypatch,
            monitor_interval_seconds=60.0,
            monitor_profiles_dir=Path(tmp_path),
        )
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        m = _parse_metrics((await client.get("/metrics")).text)
        zero_labels = {
            "deployment_id": str(dep_zero),
            "model_version": str(ver_zero),
            "dataset_version": "0.0.1",
        }
        missing_labels = {
            "deployment_id": str(dep_missing),
            "model_version": str(ver_missing),
            "dataset_version": "0.0.1",
        }

        # Measured zero baseline emits available=1, baseline=0.0, change=+20.0.
        assert _sample_value(m, "wcrs_monitor_prediction_baseline_available", **zero_labels) == 1.0
        assert _sample_value(m, "wcrs_monitor_prediction_high_risk_live_share", **zero_labels) == pytest.approx(0.20)
        assert _sample_value(m, "wcrs_monitor_prediction_high_risk_baseline_share", **zero_labels) == 0.0
        assert _sample_value(m, "wcrs_monitor_prediction_high_risk_share_change_pp", **zero_labels) == pytest.approx(20.0)

        # Unavailable baseline emits available=0 and live_share, omitting baseline and change series.
        assert _sample_value(m, "wcrs_monitor_prediction_baseline_available", **missing_labels) == 0.0
        assert _sample_value(m, "wcrs_monitor_prediction_high_risk_live_share", **missing_labels) == pytest.approx(0.20)
        assert _sample_value(m, "wcrs_monitor_prediction_high_risk_baseline_share", **missing_labels) is None
        assert _sample_value(m, "wcrs_monitor_prediction_high_risk_share_change_pp", **missing_labels) is None

        # Tampered baseline raises BaselineError -> evaluation fails -> /health/ready 503.
        raise_tampered = True
        assert await evaluate_once(app) is False
        assert (await client.get("/health/ready")).status_code == 503
        m_err = _parse_metrics((await client.get("/metrics")).text)
        assert _sample_value(m_err, "wcrs_monitor_evaluation_status") == 0.0
        assert _sample_value(m_err, "wcrs_monitor_evaluations_total", status="error") == 1.0
