"""Tests for Compose observability services, configurations, and API independence."""

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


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


def test_continuous_traffic_is_enabled_only_on_dev_deployment() -> None:
    """Deploy the generator with a self-contained dataset and a short drift window."""
    assert "traffic" not in _render_compose_config()["services"]
    services = _render_compose_config(
        COMPOSE_FILE="compose.yaml:compose.deploy.yaml", TRAFFIC_RATE="3"
    )["services"]
    traffic = services["traffic"]
    for name, service in services.items():
        if name == "migrate":
            assert service.get("restart", "no") == "no"
        else:
            assert service["restart"] == "always", name
    assert traffic["depends_on"]["api"]["condition"] == "service_healthy"
    assert "--repeat" in traffic["command"]
    assert "--rate=3" in traffic["command"]
    mount, = traffic["volumes"]
    assert mount["target"] == "/dataset.jsonl"
    assert mount["read_only"]
    assert Path(mount["source"]) == REPO_ROOT / "deploy/traffic-0.0.1.jsonl"
    monitor = services["monitor"]["environment"]
    assert monitor["MONITOR_WINDOW_HOURS"] == "0.05"
    assert monitor["MONITOR_INTERVAL_SECONDS"] == "15"


def test_compose_monitoring_services_and_retention_defaults() -> None:
    """Include all observability services in the default stack with retention defaults and overrides."""
    config = _render_compose_config()
    services = config["services"]
    expected_services = {
        "db",
        "migrate",
        "api",
        "monitor",
        "victoriametrics",
        "victorialogs",
        "fluent-bit",
        "grafana",
    }
    assert expected_services.issubset(services.keys())

    for name in expected_services:
        assert not services[name].get("profiles"), f"{name} must not require an optional profile"

    vm = services["victoriametrics"]
    assert "-retentionPeriod=30d" in vm["command"]
    assert "-storageDataPath=/victoria-metrics-data" in vm["command"]
    assert any(
        port["host_ip"] == "127.0.0.1"
        and str(port["published"]) == "8428"
        and port["target"] == 8428
        for port in vm["ports"]
    )
    assert any(
        vol["type"] == "volume" and vol["source"] == "vmdata"
        for vol in vm["volumes"]
    )

    vl = services["victorialogs"]
    assert "-retentionPeriod=14d" in vl["command"]
    assert "-storageDataPath=/victoria-logs-data" in vl["command"]
    assert vl["healthcheck"]["test"] == [
        "CMD",
        "/victoria-logs-prod",
        "-healthcheck",
        "-httpListenAddr=:9428",
    ]
    assert any(
        port["host_ip"] == "127.0.0.1"
        and str(port["published"]) == "9428"
        and port["target"] == 9428
        for port in vl["ports"]
    )
    assert any(
        vol["type"] == "volume" and vol["source"] == "vldata"
        for vol in vl["volumes"]
    )

    fb = services["fluent-bit"]
    assert any(
        port["host_ip"] == "127.0.0.1"
        and str(port["published"]) == "24224"
        and port["target"] == 24224
        for port in fb["ports"]
    )

    grafana = services["grafana"]
    assert any(
        port["host_ip"] == "127.0.0.1"
        and str(port["published"]) == "3000"
        and port["target"] == 3000
        for port in grafana["ports"]
    )
    assert any(
        vol["type"] == "volume" and vol["source"] == "grafanadata"
        for vol in grafana["volumes"]
    )
    assert "victoriametrics-logs-datasource" in grafana["environment"]["GF_INSTALL_PLUGINS"]

    assert {"pgdata", "vmdata", "vldata", "grafanadata"}.issubset(config["volumes"].keys())

    overridden = _render_compose_config(
        METRICS_RETENTION="7d",
        LOGS_RETENTION="3d",
        VM_PORT="18428",
        VL_PORT="19428",
        GRAFANA_PORT="13000",
        FLUENTBIT_PORT="12424",
    )
    assert "-retentionPeriod=7d" in overridden["services"]["victoriametrics"]["command"]
    assert "-retentionPeriod=3d" in overridden["services"]["victorialogs"]["command"]
    assert any(
        str(p["published"]) == "18428"
        for p in overridden["services"]["victoriametrics"]["ports"]
    )
    assert any(
        str(p["published"]) == "19428"
        for p in overridden["services"]["victorialogs"]["ports"]
    )
    assert any(
        str(p["published"]) == "13000"
        for p in overridden["services"]["grafana"]["ports"]
    )
    assert any(
        str(p["published"]) == "12424"
        for p in overridden["services"]["fluent-bit"]["ports"]
    )


def test_api_independent_from_monitoring_services() -> None:
    """Keep api startup and live scoring non-blocking and independent of monitoring."""
    config = _render_compose_config()
    api = config["services"]["api"]
    depends_on = api.get("depends_on", {})
    assert set(depends_on.keys()) == {"migrate"}

    logging_cfg = api["logging"]
    assert logging_cfg["driver"] == "fluentd"
    options = logging_cfg["options"]
    assert options["fluentd-async"] == "true"
    assert options["fluentd-retry-wait"] == "1s"
    assert options["mode"] == "non-blocking"
    assert options["fluentd-address"] == "127.0.0.1:24224"

    overridden = _render_compose_config(FLUENTBIT_PORT="12424")
    assert (
        overridden["services"]["api"]["logging"]["options"]["fluentd-address"]
        == "127.0.0.1:12424"
    )


def test_grafana_credentials_configurable_via_env() -> None:
    """Allow Grafana admin credentials to be overridden via environment variables."""
    overridden = _render_compose_config(
        GRAFANA_ADMIN_USER="ops-admin",
        GRAFANA_ADMIN_PASSWORD="ops-secret-value",
    )
    grafana_env = overridden["services"]["grafana"]["environment"]
    assert grafana_env["GF_SECURITY_ADMIN_USER"] == "ops-admin"
    assert grafana_env["GF_SECURITY_ADMIN_PASSWORD"] == "ops-secret-value"


def test_monitoring_config_files_wire_api_metrics_logs_and_datasources() -> None:
    """Verify scrape target, Fluent Bit JSON log forwarding, and Grafana datasources."""
    prometheus_cfg = (REPO_ROOT / "docker/victoriametrics/prometheus.yml").read_text()
    assert "metrics_path: /metrics" in prometheus_cfg
    assert "api:8000" in prometheus_cfg
    assert "monitor:8001" in prometheus_cfg

    fluent_bit_cfg = (REPO_ROOT / "docker/fluent-bit/fluent-bit.conf").read_text()
    parsers_cfg = (REPO_ROOT / "docker/fluent-bit/parsers.conf").read_text()
    assert "Name          forward" in fluent_bit_cfg
    assert "Port          24224" in fluent_bit_cfg
    assert "Key_Name      log" in fluent_bit_cfg
    assert "Reserve_Data  On" in fluent_bit_cfg
    assert "Host              victorialogs" in fluent_bit_cfg
    assert "Port              9428" in fluent_bit_cfg
    assert "/insert/jsonline" in fluent_bit_cfg
    assert "Format            json_lines" in fluent_bit_cfg
    assert "Name   wcrs_json" in parsers_cfg
    assert "Format json" in parsers_cfg

    datasources_cfg = (
        REPO_ROOT / "docker/grafana/provisioning/datasources/datasources.yaml"
    ).read_text()
    assert "name: VictoriaMetrics" in datasources_cfg
    assert "type: prometheus" in datasources_cfg
    assert "url: http://victoriametrics:8428" in datasources_cfg
    assert "name: VictoriaLogs" in datasources_cfg
    assert "type: victoriametrics-logs-datasource" in datasources_cfg
    assert "url: http://victorialogs:9428" in datasources_cfg


def test_monitor_service_wired_with_readonly_role_and_independent_of_api() -> None:
    """Wire monitor container with wcrs_monitor, configurable window settings, and no API coupling."""
    config = _render_compose_config()
    monitor = config["services"]["monitor"]
    assert set(monitor.get("depends_on", {}).keys()) == {"migrate"}
    assert set(config["services"]["api"].get("depends_on", {}).keys()) == {"migrate"}

    env = monitor["environment"]
    assert env["DB_USER"] == "wcrs_monitor"
    assert env["DB_PASSWORD"] == "test-monitor-password"
    assert str(env["MONITOR_INTERVAL_SECONDS"]) == "900"
    assert str(env["MONITOR_WINDOW_HOURS"]) == "24"
    assert str(env["MONITOR_MIN_SAMPLES"]) == "200"
    assert str(env["MONITOR_PSI_WARNING_THRESHOLD"]) == "0.10"
    assert str(env["MONITOR_PSI_HIGH_THRESHOLD"]) == "0.25"
    assert env["MONITOR_PROFILES_DIR"] == "/profiles"
    assert any(
        vol.get("source") == str(REPO_ROOT / "profiles")
        and vol.get("target") == "/profiles"
        and vol.get("read_only") is True
        for vol in monitor.get("volumes", [])
    )
    assert "--no-access-log" in " ".join(monitor["command"])
    assert "src.monitoring.app:create_monitor_app" in " ".join(monitor["command"])

    logging_cfg = monitor["logging"]
    assert logging_cfg["driver"] == "fluentd"
    assert logging_cfg["options"]["tag"] == "wcrs.monitor"
    assert logging_cfg["options"]["mode"] == "non-blocking"
    assert logging_cfg["options"]["fluentd-async"] == "true"

    overridden = _render_compose_config(
        MONITOR_INTERVAL_SECONDS="60",
        MONITOR_WINDOW_HOURS="12",
        MONITOR_MIN_SAMPLES="50",
        MONITOR_PSI_WARNING_THRESHOLD="0.15",
        MONITOR_PSI_HIGH_THRESHOLD="0.30",
        MONITOR_PORT="18001",
    )
    ov_env = overridden["services"]["monitor"]["environment"]
    assert str(ov_env["MONITOR_INTERVAL_SECONDS"]) == "60"
    assert str(ov_env["MONITOR_WINDOW_HOURS"]) == "12"
    assert str(ov_env["MONITOR_MIN_SAMPLES"]) == "50"
    assert str(ov_env["MONITOR_PSI_WARNING_THRESHOLD"]) == "0.15"
    assert str(ov_env["MONITOR_PSI_HIGH_THRESHOLD"]) == "0.30"
    assert any(
        str(p["published"]) == "18001"
        for p in overridden["services"]["monitor"]["ports"]
    )

    roles_sql = (REPO_ROOT / "docker/roles.sql").read_text()
    assert "wcrs_monitor" in roles_sql
    assert "MONITOR_PASSWORD" in roles_sql

    deploy_compose = (REPO_ROOT / "compose.deploy.yaml").read_text()
    assert "monitor:" in deploy_compose

