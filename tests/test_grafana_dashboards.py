"""Tests for Grafana dashboard provisioning, panel queries, and alert documentation."""

import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = REPO_ROOT / "docker/grafana/dashboards"
PROVISIONING_DASHBOARDS_YAML = (
    REPO_ROOT / "docker/grafana/provisioning/dashboards/dashboards.yaml"
)


def _render_compose_config(**env_overrides: str) -> dict[str, object]:
    """Render compose.yaml via `docker compose config --format json` without reading .env."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "POSTGRES_PASSWORD": "test-postgres-password",
        "MIGRATOR_PASSWORD": "test-migrator-password",
        "APP_PASSWORD": "test-app-password",
        "MONITOR_PASSWORD": "test-monitor-password",
        **env_overrides,
    }
    result = subprocess.run(
        ["docker", "compose", "--env-file", "/dev/null", "config", "--format", "json"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_compose_mounts_dashboards_and_parameterizes_all_host_ports() -> None:
    """Mount Grafana dashboards cleanly and allow overriding every host port."""
    assert PROVISIONING_DASHBOARDS_YAML.is_file()
    provisioning_text = PROVISIONING_DASHBOARDS_YAML.read_text()
    assert "apiVersion: 1" in provisioning_text
    assert "/var/lib/grafana/dashboards" in provisioning_text

    config = _render_compose_config(
        DB_PORT="55443",
        API_PORT="18013",
        MONITOR_PORT="18014",
        VM_PORT="18433",
        VL_PORT="19433",
        FLUENTBIT_PORT="24233",
        GRAFANA_PORT="13013",
    )
    services = config["services"]

    grafana = services["grafana"]
    assert any(
        vol.get("source") == str(DASHBOARD_DIR)
        and vol.get("target") == "/var/lib/grafana/dashboards"
        and vol.get("read_only") is True
        for vol in grafana["volumes"]
    )
    expected_ports = {
        "db": "55443",
        "api": "18013",
        "monitor": "18014",
        "victoriametrics": "18433",
        "victorialogs": "19433",
        "fluent-bit": "24233",
        "grafana": "13013",
    }
    for service_name, host_port in expected_ports.items():
        assert any(
            port["host_ip"] == "127.0.0.1" and str(port["published"]) == host_port
            for port in services[service_name]["ports"]
        ), f"{service_name} did not publish overridden port {host_port}"


def _iter_panels(dashboard: dict[str, object]) -> Iterator[dict[str, object]]:
    """Include panels nested in collapsed Grafana rows."""
    for panel in dashboard.get("panels", []):
        if isinstance(panel, dict):
            yield panel
            yield from _iter_panels(panel)


def _iter_panel_targets(dashboard: dict[str, object]) -> list[tuple[dict[str, object], dict[str, object]]]:
    """Flatten (panel, target) pairs from a Grafana dashboard."""
    return [
        (panel, target)
        for panel in _iter_panels(dashboard)
        for target in panel.get("targets", [])
        if isinstance(target, dict)
    ]


def _all_exprs(dashboard: dict[str, object]) -> list[str]:
    """Collect all PromQL/LogsQL expressions from dashboard targets."""
    return [
        str(target["expr"])
        for _, target in _iter_panel_targets(dashboard)
        if "expr" in target
    ]


def test_service_overview_dashboard_covers_required_panels_and_datasources() -> None:
    """Validate Service Overview JSON structure, datasources, queries, and queue omission."""
    path = DASHBOARD_DIR / "service-overview.json"
    assert path.is_file()
    dashboard = json.loads(path.read_text())

    assert dashboard["uid"] == "wcrs-service-overview"
    assert dashboard["title"]
    assert isinstance(dashboard["schemaVersion"], int)

    pairs = _iter_panel_targets(dashboard)
    assert pairs, "Dashboard must define panels with targets"

    allowed_uids = {"victoriametrics", "victorialogs"}
    for panel, target in pairs:
        ds = target.get("datasource") or panel.get("datasource")
        assert isinstance(ds, dict)
        assert ds.get("uid") in allowed_uids

    exprs = _all_exprs(dashboard)
    joined = "\n".join(exprs)
    # Request throughput & HTTP statuses
    assert "wcrs_http_requests_total" in joined
    assert "status_code" in joined
    # p50, p95, p99 latency
    assert "wcrs_http_request_duration_seconds_bucket" in joined
    assert "0.5" in joined
    assert "0.95" in joined
    assert "0.99" in joined
    # In-flight requests
    assert "wcrs_http_requests_in_progress" in joined
    # Errors (5xx)
    assert 'status_code=~"5..' in joined
    # Recent error logs in VictoriaLogs
    vl_targets = [
        (panel, target)
        for panel, target in pairs
        if (target.get("datasource") or panel.get("datasource", {})).get("uid") == "victorialogs"
    ]
    assert vl_targets
    assert any("level:error" in str(t.get("expr", "")) for _, t in vl_targets)
    # Queue latency only applies when a queue exists (direct execution has none)
    assert "wcrs_inference_queue_duration_seconds" not in joined


def test_scoring_overview_dashboard_covers_required_panels_and_exclusions() -> None:
    """Validate Scoring Overview panels, VictoriaLogs source volume, exclusions, and no drift."""
    path = DASHBOARD_DIR / "scoring-overview.json"
    assert path.is_file()
    dashboard = json.loads(path.read_text())

    assert dashboard["uid"] == "wcrs-scoring-overview"
    assert dashboard["title"]
    assert isinstance(dashboard["schemaVersion"], int)

    pairs = _iter_panel_targets(dashboard)
    assert pairs, "Dashboard must define panels with targets"

    allowed_uids = {"victoriametrics", "victorialogs"}
    for panel, target in pairs:
        ds = target.get("datasource") or panel.get("datasource")
        assert isinstance(ds, dict)
        assert ds.get("uid") in allowed_uids

    exprs = _all_exprs(dashboard)
    joined = "\n".join(exprs)

    # Active model and deployment
    assert "wcrs_active_model_info" in joined
    # Scoring throughput & outcomes
    assert "wcrs_scoring_attempts_total" in joined
    assert "status" in joined
    # Scoring latency percentiles p50, p95, p99
    assert "wcrs_scoring_duration_seconds_bucket" in joined
    assert "0.5" in joined
    assert "0.95" in joined
    assert "0.99" in joined
    # Live risk labels without raw predictions or replays mixed in
    assert "wcrs_predictions_total" in joined
    assert "risk_label" in joined
    assert "wcrs_raw_predictions_total" not in joined
    for expr in exprs:
        if "wcrs_predictions_total" in expr:
            assert "wcrs_raw_predictions_total" not in expr
            assert "wcrs_idempotency_replays_total" not in expr
    # Error codes & idempotency replays
    assert "wcrs_scoring_errors_total" in joined
    assert "wcrs_idempotency_replays_total" in joined
    # New submission volume by source system via VictoriaLogs scoring_submission_created
    vl_exprs = [
        str(target.get("expr", ""))
        for panel, target in pairs
        if (target.get("datasource") or panel.get("datasource", {})).get("uid")
        == "victorialogs"
    ]
    assert any(
        "_msg:scoring_submission_created" in expr and "source_system" in expr
        for expr in vl_exprs
    )
    summary_panels = {panel["title"]: panel for panel in dashboard["panels"] if panel["type"] == "stat"}
    assert set(summary_panels) == {
        "Live predictions", "High-risk share", "Scoring errors", "Idempotent replays",
    }
    for panel in summary_panels.values():
        query = panel["targets"][0]
        assert query["instant"] is True
        assert "$__range" in query["expr"]
    error_count = summary_panels["Scoring errors"]["targets"][0]["expr"]
    assert 'or on() (0 * (max(max_over_time(up{job="wcrs-api"}[$__range])) == 1))' in error_count

    # Omit drift analysis
    lowered_dashboard = json.dumps(dashboard).lower()
    assert "drift" not in lowered_dashboard


def test_drift_overview_dashboard_covers_readiness_states_and_monitor_health() -> None:
    """Validate Drift Overview JSON structure, datasources, readiness states, and monitor health."""
    path = DASHBOARD_DIR / "drift-overview.json"
    assert path.is_file()
    dashboard = json.loads(path.read_text())

    assert dashboard["uid"] == "wcrs-drift-overview"
    assert dashboard["title"]
    assert isinstance(dashboard["schemaVersion"], int)

    pairs = _iter_panel_targets(dashboard)
    assert pairs, "Dashboard must define panels with targets"

    allowed_uids = {"victoriametrics", "victorialogs"}
    for panel, target in pairs:
        ds = target.get("datasource") or panel.get("datasource")
        assert isinstance(ds, dict)
        assert ds.get("uid") in allowed_uids

    exprs = _all_exprs(dashboard)
    joined = "\n".join(exprs)
    assert "wcrs_monitor_evaluation_status" in joined
    assert "wcrs_monitor_last_success_timestamp_seconds" in joined
    assert "wcrs_monitor_min_samples" in joined
    assert "wcrs_monitor_deployment_active" in joined
    assert "wcrs_monitor_window_observations" in joined
    assert "wcrs_monitor_window_ready" in joined
    assert "wcrs_monitor_window_state" in joined
    assert "wcrs_monitor_feature_psi" in joined
    assert "wcrs_monitor_feature_ks_statistic" in joined
    assert "wcrs_monitor_feature_ks_pvalue" in joined
    assert "wcrs_monitor_drifted_features_share" in joined
    assert "wcrs_monitor_psi_warning_threshold" in joined
    assert "wcrs_monitor_psi_high_threshold" in joined
    visible_panels = {panel["id"]: panel for panel in dashboard["panels"]}
    assert visible_panels[13]["title"] == "Drifted feature share"
    assert visible_panels[29]["title"] == "High-risk share change (pp)"
    feature_panel = visible_panels[10]
    feature_query = feature_panel["targets"][0]["expr"]
    assert "max by (feature)" in feature_query
    assert "wcrs_monitor_deployment_active == 1" in feature_query
    assert "wcrs_monitor_window_ready == 1" in feature_query
    assert "wcrs_monitor_evaluation_status) == 1" in feature_query
    assert "wcrs_monitor_last_success_timestamp_seconds" in feature_query
    assert {
        override["matcher"]["options"]
        for override in feature_panel["fieldConfig"]["overrides"]
        if override["properties"][0]["id"] == "displayName"
    } == {
        "requested_amount", "employees", "annual_revenue",
        "revenue_per_employee", "requested_to_revenue",
    }
    assert "wcrs_monitor_prediction_high_risk_live_share" in joined
    assert "wcrs_monitor_prediction_high_risk_baseline_share" in joined
    assert "wcrs_monitor_prediction_high_risk_share_change_pp" in joined
    assert "wcrs_monitor_prediction_baseline_available" in joined

    lowered_dashboard = json.dumps(dashboard).lower()
    assert "model prediction" in lowered_dashboard
    assert "independent of repayment outcomes" in lowered_dashboard
    assert "unavailable" in lowered_dashboard

    vl_targets = [
        (panel, target)
        for panel, target in pairs
        if (target.get("datasource") or panel.get("datasource", {})).get("uid")
        == "victorialogs"
    ]
    assert vl_targets
    assert any("service:wcrs-monitor" in str(t.get("expr", "")) for _, t in vl_targets)


def test_observability_docs_cover_dashboards_and_initial_alert_conditions() -> None:
    """Verify alert conditions, rush-review VictoriaLogs filter, and relative links in docs."""
    doc_path = REPO_ROOT / "docs/observability.md"
    assert doc_path.is_file()
    content = doc_path.read_text()

    assert "```mermaid" in content
    assert "../docker/grafana/dashboards/service-overview.json" in content
    assert "../docker/grafana/dashboards/scoring-overview.json" in content
    assert "../docker/grafana/dashboards/drift-overview.json" in content
    assert "_msg:scoring_failed" in content
    assert "fast_review_required:true" in content
    assert "wcrs_scoring_attempts_total" in content
    assert "wcrs_http_request_duration_seconds_bucket" in content
    assert "wcrs_active_model_info" in content
    assert "wcrs_monitor_prediction_high_risk_live_share" in content
    assert "wcrs_monitor_prediction_high_risk_baseline_share" in content
    assert "wcrs_monitor_prediction_high_risk_share_change_pp" in content
    assert "wcrs_monitor_prediction_baseline_available" in content
    assert "independent of repayment outcomes" in content.lower()
    assert "0.01" in content
    assert "100" in content
    assert "0.5" in content or "500 ms" in content
    assert "Critical" in content
    assert "High" in content
    assert "Warning" in content
    assert "wcrs_monitor_drifted_features_share" in content
    assert "revenue_per_employee" in content
    assert "requested_to_revenue" in content
    assert "/home/" not in content
