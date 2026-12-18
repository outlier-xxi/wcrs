"""Tests for Grafana dashboard provisioning, panel queries, and alert documentation."""

import json
import os
import subprocess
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
    assert "folder:" not in provisioning_text
    assert "folderUid:" not in provisioning_text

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


def _load_dashboard() -> dict[str, object]:
    """Load the provisioned dashboard resource."""
    return json.loads((DASHBOARD_DIR / "wcrs-overview.json").read_text())


def _section_panel_names(
    layout: dict[str, object], *, include_collapsed: bool = True
) -> list[str]:
    """Follow panel references in a section's grids and nested rows."""
    if layout["kind"] == "GridLayout":
        return [item["spec"]["element"]["name"] for item in layout["spec"]["items"]]

    assert layout["kind"] == "RowsLayout"
    return [
        name
        for row in layout["spec"]["rows"]
        if include_collapsed or not row["spec"].get("collapse", False)
        for name in _section_panel_names(
            row["spec"]["layout"], include_collapsed=include_collapsed
        )
    ]


def _section_panels(section: str, *, include_collapsed: bool = True) -> list[dict]:
    """Resolve the panels displayed in one section."""
    spec = _load_dashboard()["spec"]
    row = next(row["spec"] for row in spec["layout"]["spec"]["rows"] if row["spec"]["title"] == section)
    names = _section_panel_names(row["layout"], include_collapsed=include_collapsed)
    return [spec["elements"][name]["spec"] for name in names]


def _panel_queries(panels: list[dict]) -> list[dict]:
    """Flatten the Grafana data queries for a section's panels."""
    return [
        query["spec"]["query"]
        for panel in panels
        for query in panel["data"]["spec"]["queries"]
    ]


def _all_exprs(queries: list[dict]) -> list[str]:
    """Collect all PromQL/LogsQL expressions from dashboard queries."""
    return [query["spec"]["expr"] for query in queries if "expr" in query["spec"]]


def test_provisions_one_dashboard_with_three_expanded_sections() -> None:
    """Display all three sections by default and keep diagnostics collapsed."""
    assert sorted(path.name for path in DASHBOARD_DIR.glob("*.json")) == ["wcrs-overview.json"]
    dashboard = _load_dashboard()
    assert dashboard["apiVersion"] == "dashboard.grafana.app/v2"
    assert dashboard["metadata"]["name"] == "wcrs-drift-overview"

    spec = dashboard["spec"]
    assert spec["title"] == "WCRS Overview"
    assert {link["url"] for link in spec["links"]} >= {"/alerting/list", "/explore"}
    assert spec["layout"]["kind"] == "RowsLayout"
    sections = [row["spec"] for row in spec["layout"]["spec"]["rows"]]
    assert [section["title"] for section in sections] == ["Drift", "Scoring", "Service"]
    assert all(not section["collapse"] for section in sections)

    names = _section_panel_names(spec["layout"])
    assert sorted(names) == sorted(spec["elements"])
    panels = [spec["elements"][name]["spec"] for name in names]
    assert len({panel["id"] for panel in panels}) == len(panels)
    assert {query["datasource"]["name"] for query in _panel_queries(panels)} == {
        "victoriametrics", "victorialogs",
    }

    for section in sections[:2]:
        rows = [row["spec"] for row in section["layout"]["spec"]["rows"]]
        assert [row["title"] for row in rows if row["collapse"]] == [
            f"{section['title']} diagnostics",
        ]


def test_service_section_covers_required_panels_and_datasources() -> None:
    """Validate Service queries, log datasource, and queue omission."""
    queries = _panel_queries(_section_panels("Service"))
    exprs = _all_exprs(queries)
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
    assert any(
        "level:error" in query["spec"]["expr"]
        for query in queries
        if query["datasource"]["name"] == "victorialogs"
    )
    # Queue latency only applies when a queue exists (direct execution has none)
    assert "wcrs_inference_queue_duration_seconds" not in joined


def test_service_distinguishes_idle_traffic_from_missing_scrapes() -> None:
    """Only show current traffic when the API is observable."""
    panels = {p["id"]: p for p in _section_panels("Service")}
    for panel_id in (201, 202, 203, 204, 211):
        panel = panels[panel_id]
        query = _panel_queries([panel])[0]["spec"]
        assert query["instant"] and not query["range"]
        assert 'up{job="wcrs-api"}' in query["expr"]
        assert panel["vizConfig"]["spec"]["fieldConfig"]["defaults"].get("noValue") != "0"

    for panel_id in (201, 202, 205, 209):
        query = _panel_queries([panels[panel_id]])[0]["spec"]
        assert 'route!~"/metrics|/health/.*"' in query["expr"]
    for panel_id in (203, 204, 206, 207, 208):
        assert all("route!~" not in expr for expr in _all_exprs(_panel_queries([panels[panel_id]])))
    p207_steps = panels[207]["vizConfig"]["spec"]["fieldConfig"]["defaults"]["thresholds"]["steps"]
    assert [step["value"] for step in p207_steps] == [None, 0.5]


def test_scoring_section_covers_required_panels_and_exclusions() -> None:
    """Validate Scoring metrics, source volumes, and selected-range summaries."""
    queries = _panel_queries(_section_panels("Scoring"))
    exprs = _all_exprs(queries)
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
        query["spec"]["expr"]
        for query in queries
        if query["datasource"]["name"] == "victorialogs"
    ]
    assert any(
        "_msg:scoring_submission_created" in expr and "source_system" in expr
        for expr in vl_exprs
    )
    summary_panels = {
        panel["title"]: panel
        for panel in _section_panels("Scoring", include_collapsed=False)
        if panel["vizConfig"]["group"] == "stat"
    }
    assert set(summary_panels) == {
        "Predictions", "High-risk share", "Scoring errors", "Replays",
    }
    for panel in summary_panels.values():
        query = _panel_queries([panel])[0]["spec"]
        assert query["instant"] is True
        assert "$__range" in query["expr"]
        defaults = panel["vizConfig"]["spec"]["fieldConfig"]["defaults"]
        assert defaults["noValue"] == "No API data"
    share = summary_panels["High-risk share"]
    assert 'max_over_time(up{job="wcrs-api"}[$__range])' in _panel_queries([share])[0]["spec"]["expr"]
    error_count = _panel_queries([summary_panels["Scoring errors"]])[0]["spec"]["expr"]
    assert 'or on() (0 * (max(max_over_time(up{job="wcrs-api"}[$__range])) == 1))' in error_count
    scoring_panels = {panel["id"]: panel for panel in _section_panels("Scoring")}
    replays_expr = _panel_queries([scoring_panels[109]])[0]["spec"]["expr"]
    assert 'up{job="wcrs-api"}' in replays_expr
    assert "No replays" in replays_expr
    assert scoring_panels[107]["vizConfig"]["spec"]["options"]["showUnfilled"] is False

    # Omit drift analysis
    assert "wcrs_monitor_" not in joined


def test_drift_section_covers_readiness_states_and_monitor_health() -> None:
    """Validate Drift metrics, readiness states, and linked alert panels."""
    panels = _section_panels("Drift")
    queries = _panel_queries(panels)
    exprs = _all_exprs(queries)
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
    visible_panels = {panel["id"]: panel for panel in _section_panels("Drift", include_collapsed=False)}
    assert visible_panels[1]["title"] == "Monitor"
    assert visible_panels[2]["title"] == "Last success"
    share_panel = visible_panels[13]
    assert share_panel["title"] == "Drifted feature share"
    assert share_panel["vizConfig"]["group"] == "timeseries"
    share_query = _panel_queries([share_panel])[0]["spec"]
    assert share_query["range"] is True
    assert share_query["instant"] is False
    assert "wcrs_monitor_window_ready == 1" in share_query["expr"]
    share_field = share_panel["vizConfig"]["spec"]["fieldConfig"]["defaults"]
    assert share_field["unit"] == "percentunit"
    assert share_field["custom"]["spanNulls"] is False
    assert share_field["thresholds"]["steps"][-1]["value"] == 0.4
    assert visible_panels[29]["title"] == "High-risk share change (pp)"
    feature_panel = visible_panels[10]
    feature_query = _panel_queries([feature_panel])[0]["spec"]["expr"]
    assert "max by (feature)" in feature_query
    assert "wcrs_monitor_deployment_active == 1" in feature_query
    assert "wcrs_monitor_window_ready == 1" in feature_query
    assert "wcrs_monitor_evaluation_status) == 1" in feature_query
    assert "wcrs_monitor_last_success_timestamp_seconds" in feature_query
    assert {
        override["matcher"]["options"]
        for override in feature_panel["vizConfig"]["spec"]["fieldConfig"]["overrides"]
        if override["properties"][0]["id"] == "displayName"
    } == {
        "requested_amount", "employees", "annual_revenue",
        "revenue_per_employee", "requested_to_revenue",
    }
    assert "wcrs_monitor_prediction_high_risk_live_share" in joined
    assert "wcrs_monitor_prediction_high_risk_baseline_share" in joined
    assert "wcrs_monitor_prediction_high_risk_share_change_pp" in joined
    assert "wcrs_monitor_prediction_baseline_available" in joined

    panel_text = json.dumps(panels).lower()
    assert "model prediction" in panel_text
    assert "independent of repayment outcomes" in panel_text
    assert "unavailable" in panel_text

    assert any(
        "service:wcrs-monitor" in query["spec"]["expr"]
        for query in queries
        if query["datasource"]["name"] == "victorialogs"
    )


def test_drift_summary_requires_a_fresh_window_and_matches_alert_limits() -> None:
    """Keep the current snapshot separate from the historical chart values."""
    panels = {p["id"]: p for p in _section_panels("Drift", include_collapsed=False)}
    monitor = panels[1]
    states = monitor["vizConfig"]["spec"]["fieldConfig"]["defaults"]["mappings"][0]["options"]
    assert {"Healthy", "Failed", "Stale", "Starting", "Down"} <= {
        state["text"] for state in states.values()
    }
    for panel_id in (1, 5, 6, 32, 33):
        for query in _panel_queries([panels[panel_id]]):
            spec = query["spec"]
            assert spec["instant"] and not spec["range"]
            assert 'up{job="wcrs-monitor"}' in spec["expr"]
            assert "wcrs_monitor_evaluation_status" in spec["expr"]
            assert "wcrs_monitor_last_success_timestamp_seconds" in spec["expr"]
            assert "2 * max(wcrs_monitor_evaluation_interval_seconds) + 30" in spec["expr"]

    feature = _panel_queries([panels[32]])[0]["spec"]["expr"]
    assert "wcrs_monitor_feature_psi" in feature
    assert "wcrs_monitor_psi_high_threshold" in feature
    assert "wcrs_monitor_drifted_features_share" in feature and ">= bool 0.4" in feature
    assert "or on() vector(0)" in feature
    assert "wcrs_monitor_window_ready == 1" in feature
    feature_states = panels[32]["vizConfig"]["spec"]["fieldConfig"]["defaults"]["mappings"][0]["options"]
    assert feature_states["3"]["text"] == "High + widespread"

    # PSI threshold lines stay visible on the chart without crowding the ranked 5-feature legend.
    hidden_legend = {
        ov["matcher"]["options"]
        for ov in panels[10]["vizConfig"]["spec"]["fieldConfig"]["overrides"]
        if any(
            prop["id"] == "custom.hideFrom" and prop["value"].get("legend") is True
            for prop in ov["properties"]
        )
    }
    assert hidden_legend == {"Warning threshold", "High threshold"}

    # Side-by-side feature drift breakdown table merges PSI, KS stat, and KS p-value.
    breakdown = panels[34]
    assert breakdown["vizConfig"]["group"] == "table"
    breakdown_exprs = _all_exprs(_panel_queries([breakdown]))
    assert any("wcrs_monitor_feature_psi" in expr for expr in breakdown_exprs)
    assert any("wcrs_monitor_feature_ks_statistic" in expr for expr in breakdown_exprs)
    assert any("wcrs_monitor_feature_ks_pvalue" in expr for expr in breakdown_exprs)
    assert [t["kind"] for t in breakdown["data"]["spec"]["transformations"]] == [
        "merge",
        "organize",
        "sortBy",
    ]

    all_drift = {p["id"]: p for p in _section_panels("Drift", include_collapsed=True)}
    p12_steps = all_drift[12]["vizConfig"]["spec"]["fieldConfig"]["defaults"]["thresholds"]["steps"]
    assert [step["value"] for step in p12_steps] == [None, 0.05]

    gap = _panel_queries([panels[33]])[0]["spec"]["expr"]
    assert gap == _panel_queries([panels[29]])[0]["spec"]["expr"]
    assert "wcrs_monitor_window_ready == 1" in gap
    assert "wcrs_monitor_prediction_baseline_available == 1" in gap
    chart = panels[29]["vizConfig"]["spec"]["fieldConfig"]["defaults"]
    assert [step["value"] for step in chart["thresholds"]["steps"]] == [None, -10, 10]


def test_observability_docs_cover_dashboards_and_initial_alert_conditions() -> None:
    """Verify alert conditions, rush-review VictoriaLogs filter, and relative links in docs."""
    doc_path = REPO_ROOT / "docs/observability.md"
    assert doc_path.is_file()
    content = doc_path.read_text()

    assert "```mermaid" in content
    assert "../docker/grafana/dashboards/wcrs-overview.json" in content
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
