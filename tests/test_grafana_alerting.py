"""Tests for provisioned Grafana monitor-health alert rules and failure behavior."""

import asyncio
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Self
from uuid import uuid7

import httpx
import pytest
import sqlalchemy as sa
from prometheus_client.parser import text_string_to_metric_families
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.app import create_app
from src.common.settings import MonitorSettings, Settings
from src.monitoring.app import create_monitor_app, evaluate_once
from src.monitoring.readiness import (
    DeploymentReadiness,
    ReadinessSnapshot,
    ReadinessState,
)
from tests.conftest import PostgresTestSettings

REPO_ROOT = Path(__file__).resolve().parent.parent
ALERTING_DIR = REPO_ROOT / "docker/grafana/provisioning/alerting"
MONITOR_HEALTH_ALERTS_YAML = ALERTING_DIR / "monitor-health.yaml"


def _parse_scalar(raw: str) -> object:
    """Parse a YAML scalar token into bool, int, float, or str."""
    value = raw.strip()
    if not value:
        return ""
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        return value[1:-1]
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in {"null", "~"}:
        return None
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    if re.fullmatch(r"-?\d+\.\d+", value):
        return float(value)
    return value


def _strip_comment(line: str) -> str:
    """Remove trailing unquoted YAML comments."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx].rstrip()
    return line.rstrip()


def _load_yaml(text: str) -> object:
    """Parse a strict indentation-based YAML subset used by Grafana provisioning files."""
    tokens: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((indent, cleaned.strip()))

    def parse_block(index: int, expected_indent: int) -> tuple[object, int]:
        if index >= len(tokens):
            return {}, index
        _, first = tokens[index]
        if first.startswith("- ") or first == "-":
            return parse_list(index, expected_indent)
        return parse_dict(index, expected_indent)

    def parse_list(index: int, list_indent: int) -> tuple[list[object], int]:
        items: list[object] = []
        while index < len(tokens):
            indent, content = tokens[index]
            if indent < list_indent or not (content.startswith("- ") or content == "-"):
                break
            if indent > list_indent:
                break
            rest = content[1:].strip() if content == "-" else content[2:].strip()
            if not rest:
                child, index = parse_block(index + 1, tokens[index + 1][0])
                items.append(child)
            elif ":" in rest and not rest.startswith(('"', "'")):
                key, _, val = rest.partition(":")
                item: dict[str, object] = {}
                val_stripped = val.strip()
                item_indent = indent + 2
                if val_stripped:
                    item[key.strip()] = _parse_scalar(val_stripped)
                    index += 1
                else:
                    child, index = parse_block(index + 1, tokens[index + 1][0])
                    item[key.strip()] = child
                while index < len(tokens) and tokens[index][0] >= item_indent:
                    if tokens[index][0] == item_indent and tokens[index][1].startswith("- "):
                        break
                    sub_dict, index = parse_dict(index, item_indent)
                    item.update(sub_dict)
                items.append(item)
            else:
                items.append(_parse_scalar(rest))
                index += 1
        return items, index

    def parse_dict(index: int, dict_indent: int) -> tuple[dict[str, object], int]:
        mapping: dict[str, object] = {}
        while index < len(tokens):
            indent, content = tokens[index]
            if indent < dict_indent or content.startswith("- ") or content == "-":
                break
            if indent > dict_indent:
                break
            key, sep, val = content.partition(":")
            if not sep:
                raise ValueError(f"Expected key: value at line {content!r}")
            val_stripped = val.strip()
            if val_stripped in {"|", ">"}:
                block_lines: list[str] = []
                index += 1
                if index < len(tokens):
                    block_indent = tokens[index][0]
                    while index < len(tokens) and tokens[index][0] >= block_indent:
                        block_lines.append(tokens[index][1])
                        index += 1
                joiner = " " if val_stripped == ">" else "\n"
                mapping[key.strip()] = joiner.join(block_lines)
            elif val_stripped:
                mapping[key.strip()] = _parse_scalar(val_stripped)
                index += 1
            else:
                if index + 1 < len(tokens) and tokens[index + 1][0] > indent:
                    child, index = parse_block(index + 1, tokens[index + 1][0])
                    mapping[key.strip()] = child
                elif index + 1 < len(tokens) and tokens[index + 1][0] == indent and (
                    tokens[index + 1][1].startswith("- ") or tokens[index + 1][1] == "-"
                ):
                    child, index = parse_list(index + 1, indent)
                    mapping[key.strip()] = child
                else:
                    mapping[key.strip()] = {}
                    index += 1
        return mapping, index

    parsed, _ = parse_block(0, tokens[0][0])
    return parsed


def test_provisioned_monitor_health_alerts_cover_failures_and_staleness() -> None:
    """Provision Grafana unified alerts for failed evaluations and stale/missing monitor."""
    assert MONITOR_HEALTH_ALERTS_YAML.is_file()
    doc = _load_yaml(MONITOR_HEALTH_ALERTS_YAML.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    assert doc["apiVersion"] == 1

    groups = doc["groups"]
    assert isinstance(groups, list) and len(groups) == 1
    group = groups[0]
    assert group["orgId"] == 1
    assert group["folder"] == "WCRS"
    assert group["name"] == "wcrs-monitor-health"
    assert group["interval"] == "10s"

    rules = {rule["uid"]: rule for rule in group["rules"]}
    assert set(rules.keys()) == {
        "wcrs-monitor-eval-failed",
        "wcrs-monitor-stale-or-missing",
    }

    eval_failed = rules["wcrs-monitor-eval-failed"]
    assert eval_failed["noDataState"] == "OK"
    assert eval_failed["executionErrorState"] == "Alerting"
    assert eval_failed["for"] == "1m"
    assert eval_failed["isPaused"] is False
    eval_query = eval_failed["data"][0]
    assert eval_query["datasourceUid"] == "victoriametrics"
    eval_expr = eval_query["model"]["expr"]
    assert "wcrs_monitor_evaluation_status" in eval_expr
    assert "wcrs_monitor_evaluations_total" in eval_expr
    assert 'up{job="wcrs-monitor"}' in eval_expr

    stale_rule = rules["wcrs-monitor-stale-or-missing"]
    assert stale_rule["noDataState"] == "Alerting"
    assert stale_rule["executionErrorState"] == "Alerting"
    assert stale_rule["for"] == "1m"
    assert stale_rule["isPaused"] is False
    stale_query = stale_rule["data"][0]
    assert stale_query["datasourceUid"] == "victoriametrics"
    stale_expr = stale_query["model"]["expr"]
    assert "wcrs_monitor_last_success_timestamp_seconds" in stale_expr
    assert "wcrs_monitor_evaluation_interval_seconds" in stale_expr
    assert 'up{job="wcrs-monitor"}' in stale_expr
    assert "absent(" in stale_expr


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


def _eval_failed_alert_signal(
    metrics: dict[str, list[tuple[dict[str, str], float]]], *, target_up: float | None
) -> float:
    """Evaluate the provisioned evaluation-failed alert condition against parsed metrics."""
    if target_up is None:
        return 0.0
    eval_status = _sample_value(metrics, "wcrs_monitor_evaluation_status")
    eval_total = sum(v for _, v in metrics.get("wcrs_monitor_evaluations_total", []))
    if eval_status is None or eval_total <= 0:
        return 0.0
    return (1.0 - eval_status) * (1.0 if eval_total > 0 else 0.0) * (1.0 if target_up == 1.0 else 0.0)


def _stale_or_missing_alert_signal(
    metrics: dict[str, list[tuple[dict[str, str], float]]],
    *,
    target_up: float | None,
    now_ts: float,
) -> float:
    """Evaluate the provisioned stale-or-missing alert condition against parsed metrics."""
    if target_up != 1.0:
        return 1.0
    last_success = _sample_value(metrics, "wcrs_monitor_last_success_timestamp_seconds")
    interval = _sample_value(metrics, "wcrs_monitor_evaluation_interval_seconds")
    if last_success is None or interval is None:
        return 1.0
    return 1.0 if (now_ts - last_success) > (2.0 * interval + 30.0) else 0.0


@pytest.mark.anyio
async def test_unready_collecting_window_refreshes_last_success_and_raises_no_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep evaluation healthy and refresh last-success timestamp when traffic is insufficient."""
    dep_id = uuid7()
    ver_id = uuid7()
    now = datetime.now(UTC)
    observations = [0, 42]
    call_idx = 0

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
        nonlocal call_idx
        del conn, window, min_samples, evaluated_at
        count = observations[min(call_idx, len(observations) - 1)]
        call_idx += 1
        state = ReadinessState.EMPTY if count == 0 else ReadinessState.COLLECTING
        return ReadinessSnapshot(
            evaluated_at=now,
            window_start=now - timedelta(hours=24),
            min_samples=200,
            deployments=(
                DeploymentReadiness(
                    deployment_id=dep_id,
                    model_version=ver_id,
                    observation_count=count,
                    min_samples=200,
                    state=state,
                    is_ready=False,
                    is_active=True,
                    training_dataset_version="0.0.1",
                ),
            ),
        )

    timestamps = iter([1_700_000_100.0, 1_700_000_160.0])

    class FakeTime:
        @staticmethod
        def monotonic() -> float:
            return 1.0

        @staticmethod
        def time() -> float:
            return next(timestamps)

    monkeypatch.setattr("src.monitoring.app.create_db_engine", lambda _s: DummyEngine())
    monkeypatch.setattr("src.monitoring.app.evaluate_window_readiness", fake_eval)
    monkeypatch.setattr("src.monitoring.app.time", FakeTime())
    monkeypatch.setenv("MONITOR_PASSWORD", "monitor-secret")

    app = create_monitor_app(
        MonitorSettings(
            _env_file=None,
            monitor_interval_seconds=900.0,
            monitor_window_hours=24.0,
            monitor_min_samples=200,
            monitor_profiles_dir=REPO_ROOT / "profiles",
        )
    )
    # Pre-startup uninitialized registry must not trigger evaluation-failed alert.
    pre_metrics = _parse_metrics(app.state.metrics.render_latest().decode())
    assert _eval_failed_alert_signal(pre_metrics, target_up=1.0) == 0.0

    labels = {"deployment_id": str(dep_id), "model_version": str(ver_id)}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://monitor-test"
        ) as client,
    ):
        assert (await client.get("/health/ready")).status_code == 200
        m1 = _parse_metrics((await client.get("/metrics")).text)
        assert _sample_value(m1, "wcrs_monitor_evaluation_status") == 1.0
        assert _sample_value(m1, "wcrs_monitor_window_ready", **labels) == 0.0
        assert _sample_value(m1, "wcrs_monitor_last_success_timestamp_seconds") == 1_700_000_100.0
        assert _eval_failed_alert_signal(m1, target_up=1.0) == 0.0
        assert _stale_or_missing_alert_signal(m1, target_up=1.0, now_ts=1_700_000_110.0) == 0.0

        assert await evaluate_once(app) is True
        m2 = _parse_metrics((await client.get("/metrics")).text)
        assert _sample_value(m2, "wcrs_monitor_evaluation_status") == 1.0
        assert _sample_value(m2, "wcrs_monitor_window_observations", **labels) == 42.0
        assert _sample_value(m2, "wcrs_monitor_window_ready", **labels) == 0.0
        assert _sample_value(m2, "wcrs_monitor_window_state", **labels, state="collecting") == 1.0
        assert _sample_value(m2, "wcrs_monitor_last_success_timestamp_seconds") == 1_700_000_160.0
        assert _eval_failed_alert_signal(m2, target_up=1.0) == 0.0
        assert _stale_or_missing_alert_signal(m2, target_up=1.0, now_ts=1_700_001_060.0) == 0.0
        # Exceeding 2 * 900 + 30 = 1830s trips stale signal.
        assert _stale_or_missing_alert_signal(m2, target_up=1.0, now_ts=1_700_001_991.0) == 1.0
        # Stopped monitor (up == 0) trips stale/missing signal, not eval-failed.
        assert _eval_failed_alert_signal(m2, target_up=0.0) == 0.0
        assert _stale_or_missing_alert_signal(m2, target_up=0.0, now_ts=1_700_000_165.0) == 1.0


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires PostgreSQL 18 for monitor DB failure and recovery integration test",
)
@pytest.mark.anyio
async def test_monitor_postgres_db_read_failure_and_recovery_preserves_live_scoring(
    isolated_monitor_database: tuple[sa.URL, sa.URL],
    postgres_test_settings: PostgresTestSettings,
) -> None:
    """Detect monitor DB permission failure, keep API scoring up, and clear on restore."""
    app_url, monitor_url = isolated_monitor_database
    api_app = create_app(
        Settings(
            _env_file=None,
            db_host=app_url.host or "127.0.0.1",
            db_port=app_url.port or 5432,
            db_name=app_url.database or "wcrs",
            db_user=app_url.username or "wcrs_app",
            db_password=SecretStr(app_url.password or ""),
        )
    )
    monitor_app = create_monitor_app(
        MonitorSettings(
            _env_file=None,
            db_host=monitor_url.host or "127.0.0.1",
            db_port=monitor_url.port or 5432,
            db_name=monitor_url.database or "wcrs",
            db_user=monitor_url.username or "wcrs_monitor",
            db_password=SecretStr(monitor_url.password or ""),
            monitor_interval_seconds=0.05,
            monitor_window_hours=24.0,
            monitor_min_samples=5,
            monitor_profiles_dir=REPO_ROOT / "profiles",
        )
    )

    migrator_url = app_url.set(
        username="wcrs_migrator",
        password=postgres_test_settings.migrator_password.get_secret_value(),
    )
    migrator_engine = create_async_engine(migrator_url)

    try:
        async with (
            api_app.router.lifespan_context(api_app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api_app), base_url="http://api-test"
            ) as api_client,
            monitor_app.router.lifespan_context(monitor_app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=monitor_app),
                base_url="http://monitor-test",
            ) as mon_client,
        ):
            m_ok = _parse_metrics((await mon_client.get("/metrics")).text)
            assert _sample_value(m_ok, "wcrs_monitor_evaluation_status") == 1.0
            first_success = _sample_value(m_ok, "wcrs_monitor_last_success_timestamp_seconds")
            assert first_success is not None and first_success > 0
            assert _eval_failed_alert_signal(m_ok, target_up=1.0) == 0.0

            # Revoke SELECT on scoring_results from wcrs_monitor.
            async with migrator_engine.begin() as conn:
                await conn.execute(sa.DDL("REVOKE SELECT ON scoring_results FROM wcrs_monitor"))

            for _ in range(40):
                m_fail = _parse_metrics((await mon_client.get("/metrics")).text)
                if _sample_value(m_fail, "wcrs_monitor_evaluation_status") == 0.0:
                    break
                await asyncio.sleep(0.03)
            else:
                pytest.fail("Monitor did not report evaluation failure after REVOKE SELECT")

            assert (await mon_client.get("/health/live")).status_code == 200
            assert (await mon_client.get("/health/ready")).status_code == 503
            assert _sample_value(m_fail, "wcrs_monitor_evaluations_total", status="error") >= 1.0
            assert (
                _sample_value(m_fail, "wcrs_monitor_last_success_timestamp_seconds")
                == first_success
            )
            assert _eval_failed_alert_signal(m_fail, target_up=1.0) == 1.0

            # Live scoring on API continues unaffected while monitor fails.
            assert (await api_client.get("/health/ready")).status_code == 200
            company_id = (
                await api_client.post(
                    "/api/v1/business/companies",
                    json={
                        "tax_id": "B99887766",
                        "name": "Alert Recovery SL",
                        "ine_community_code": "13",
                        "nace_code": "K",
                    },
                )
            ).json()["company_id"]
            await api_client.post(
                f"/api/v1/business/companies/{company_id}/details",
                json={
                    "effective_at": "2026-01-01T00:00:00Z",
                    "employees": 20,
                    "annual_revenue": "1200000.00",
                    "currency": "EUR",
                },
            )
            sub_resp = await api_client.post(
                "/api/v1/business/scoring-submissions",
                headers={"Idempotency-Key": str(uuid7())},
                json={
                    "source_system": "legacy_crm",
                    "external_application_id": "ALERT-TEST-1",
                    "company_id": company_id,
                    "requested_amount": "100000.00",
                    "currency": "EUR",
                },
            )
            assert sub_resp.status_code == 201

            # Restore SELECT permission -> monitor recovers and refreshes last-success time.
            async with migrator_engine.begin() as conn:
                await conn.execute(sa.DDL("GRANT SELECT ON scoring_results TO wcrs_monitor"))

            for _ in range(40):
                m_rec = _parse_metrics((await mon_client.get("/metrics")).text)
                rec_ts = _sample_value(m_rec, "wcrs_monitor_last_success_timestamp_seconds")
                if (
                    _sample_value(m_rec, "wcrs_monitor_evaluation_status") == 1.0
                    and rec_ts is not None
                    and rec_ts > first_success
                ):
                    break
                await asyncio.sleep(0.03)
            else:
                pytest.fail("Monitor did not recover after GRANT SELECT")

            assert (await mon_client.get("/health/ready")).status_code == 200
            assert _eval_failed_alert_signal(m_rec, target_up=1.0) == 0.0
    finally:
        await migrator_engine.dispose()


def test_observability_docs_cover_monitor_health_alerts() -> None:
    """Verify docs/observability.md documents monitor health alerts, freshness limit, and startup."""
    obs_path = REPO_ROOT / "docs/observability.md"
    content = obs_path.read_text(encoding="utf-8")

    assert "## Monitor health alerts" in content
    assert "../docker/grafana/provisioning/alerting/monitor-health.yaml" in content
    assert "wcrs_monitor_evaluation_status" in content
    assert "wcrs_monitor_evaluations_total" in content
    assert "wcrs_monitor_last_success_timestamp_seconds" in content
    assert "wcrs_monitor_evaluation_interval_seconds" in content
    assert "wcrs_monitor_window_ready" in content
    assert "2 * wcrs_monitor_evaluation_interval_seconds + 30" in content
    assert "1m" in content
    assert "/home/" not in content
