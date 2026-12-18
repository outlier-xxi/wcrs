"""Tests for service runtime and budget settings."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from src.common.settings import MonitorSettings, Settings
from tests.conftest import PostgresTestSettings


def test_settings_defaults_and_credential_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Apply spec timeout defaults and avoid exposing secrets in repr/str."""
    monkeypatch.setenv("DB_PASSWORD", "super-secret-value")
    settings = Settings(_env_file=None)

    assert settings.db_user == "wcrs_app"
    assert settings.db_pool_timeout == 1.0
    assert settings.db_statement_timeout == 2.0
    assert settings.model_timeout == 2.0
    assert settings.http_timeout == 5.0
    assert settings.model_recovery_interval == 5.0
    assert settings.db_pool_size == 5
    assert settings.db_max_overflow == 10
    assert settings.api_host == "127.0.0.1"
    assert settings.api_port == 8000
    assert settings.service_name == "wcrs-api"
    assert settings.environment == "local"
    assert settings.build_version
    assert "super-secret-value" not in repr(settings)
    assert "super-secret-value" not in str(settings)


def test_settings_accepts_budget_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allow environment overrides for runtime metadata and budgets."""
    monkeypatch.setenv("DB_PASSWORD", "test-secret")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "0.25")
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT", "1.5")
    monkeypatch.setenv("MODEL_TIMEOUT", "0.75")
    monkeypatch.setenv("HTTP_TIMEOUT", "3.0")
    monkeypatch.setenv("MODEL_RECOVERY_INTERVAL", "1.25")
    monkeypatch.setenv("DB_POOL_SIZE", "2")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    monkeypatch.setenv("API_HOST", "0.0.0.0")
    monkeypatch.setenv("API_PORT", "9000")
    monkeypatch.setenv("SERVICE_NAME", "wcrs-staging")
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("BUILD_VERSION", "abc1234")

    settings = Settings(_env_file=None)

    assert settings.db_pool_timeout == 0.25
    assert settings.db_statement_timeout == 1.5
    assert settings.model_timeout == 0.75
    assert settings.http_timeout == 3.0
    assert settings.model_recovery_interval == 1.25
    assert settings.db_pool_size == 2
    assert settings.db_max_overflow == 0
    assert settings.api_host == "0.0.0.0"
    assert settings.api_port == 9000
    assert settings.service_name == "wcrs-staging"
    assert settings.environment == "staging"
    assert settings.build_version == "abc1234"


@pytest.mark.parametrize(
    ("env_var", "value"),
    [
        ("DB_POOL_TIMEOUT", "0"),
        ("DB_STATEMENT_TIMEOUT", "-1"),
        ("MODEL_TIMEOUT", "0"),
        ("HTTP_TIMEOUT", "-0.5"),
        ("MODEL_RECOVERY_INTERVAL", "0"),
        ("DB_POOL_SIZE", "0"),
        ("DB_MAX_OVERFLOW", "-1"),
        ("API_PORT", "0"),
        ("API_PORT", "65536"),
    ],
)
def test_settings_rejects_invalid_budgets_and_ports(
    monkeypatch: pytest.MonkeyPatch, env_var: str, value: str
) -> None:
    """Reject non-positive budgets, invalid pool bounds, and out-of-range ports."""
    monkeypatch.setenv("DB_PASSWORD", "test-secret")
    monkeypatch.setenv(env_var, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_monitor_settings_defaults_and_credential_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Apply drift monitor defaults (15m, 24h, 200 samples) and read-only role."""
    monkeypatch.setenv("MONITOR_PASSWORD", "monitor-secret-value")
    settings = MonitorSettings(_env_file=None)

    assert settings.service_name == "wcrs-monitor"
    assert settings.environment == "local"
    assert settings.build_version
    assert settings.monitor_host == "127.0.0.1"
    assert settings.monitor_port == 8001
    assert settings.db_user == "wcrs_monitor"
    assert settings.monitor_interval_seconds == 900.0
    assert settings.monitor_window_hours == 24.0
    assert settings.monitor_min_samples == 200
    assert settings.monitor_psi_warning_threshold == pytest.approx(0.10)
    assert settings.monitor_psi_high_threshold == pytest.approx(0.25)
    assert str(settings.monitor_profiles_dir) == "profiles"
    assert settings.database_url.username == "wcrs_monitor"
    assert "monitor-secret-value" not in repr(settings)
    assert "monitor-secret-value" not in str(settings)


def test_monitor_settings_accepts_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allow overriding interval, window, minimum observations, and host/port."""
    monkeypatch.setenv("DB_PASSWORD", "override-secret")
    monkeypatch.setenv("MONITOR_INTERVAL_SECONDS", "30.5")
    monkeypatch.setenv("MONITOR_WINDOW_HOURS", "12")
    monkeypatch.setenv("MONITOR_MIN_SAMPLES", "50")
    monkeypatch.setenv("MONITOR_HOST", "0.0.0.0")
    monkeypatch.setenv("MONITOR_PORT", "9001")
    monkeypatch.setenv("MONITOR_PSI_WARNING_THRESHOLD", "0.15")
    monkeypatch.setenv("MONITOR_PSI_HIGH_THRESHOLD", "0.30")
    monkeypatch.setenv("MONITOR_PROFILES_DIR", "/profiles")
    monkeypatch.setenv("SERVICE_NAME", "wcrs-monitor-dev")

    settings = MonitorSettings(_env_file=None)

    assert settings.monitor_interval_seconds == 30.5
    assert settings.monitor_window_hours == 12.0
    assert settings.monitor_min_samples == 50
    assert settings.monitor_psi_warning_threshold == pytest.approx(0.15)
    assert settings.monitor_psi_high_threshold == pytest.approx(0.30)
    assert settings.monitor_host == "0.0.0.0"
    assert settings.monitor_port == 9001
    assert str(settings.monitor_profiles_dir) == "/profiles"
    assert settings.service_name == "wcrs-monitor-dev"


@pytest.mark.parametrize(
    ("env_var", "value"),
    [
        ("MONITOR_INTERVAL_SECONDS", "0"),
        ("MONITOR_INTERVAL_SECONDS", "-5"),
        ("MONITOR_WINDOW_HOURS", "0"),
        ("MONITOR_WINDOW_HOURS", "-1"),
        ("MONITOR_MIN_SAMPLES", "0"),
        ("MONITOR_MIN_SAMPLES", "-10"),
        ("MONITOR_PORT", "0"),
        ("MONITOR_PORT", "65536"),
        ("MONITOR_PSI_WARNING_THRESHOLD", "0"),
        ("MONITOR_PSI_WARNING_THRESHOLD", "-0.1"),
        ("MONITOR_PSI_HIGH_THRESHOLD", "0.10"),
        ("MONITOR_PSI_HIGH_THRESHOLD", "0.05"),
    ],
)
def test_monitor_settings_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, env_var: str, value: str
) -> None:
    """Reject non-positive intervals, windows, minimum sample sizes, and invalid ports."""
    monkeypatch.setenv("MONITOR_PASSWORD", "monitor-secret")
    monkeypatch.setenv(env_var, value)
    with pytest.raises(ValidationError):
        MonitorSettings(_env_file=None)


def test_postgres_test_settings_loads_monitor_password_from_env_or_dotenv(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Load optional monitor_password from .env or environment in PostgresTestSettings."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "POSTGRES_PASSWORD=pg-pw\nMIGRATOR_PASSWORD=mig-pw\nAPP_PASSWORD=app-pw\nMONITOR_PASSWORD=dotenv-mon-pw\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("MONITOR_PASSWORD", raising=False)
    loaded = PostgresTestSettings(_env_file=env_file)
    assert loaded.monitor_password is not None
    assert loaded.monitor_password.get_secret_value() == "dotenv-mon-pw"

    env_file_no_mon = tmp_path / ".env.nomon"
    env_file_no_mon.write_text(
        "POSTGRES_PASSWORD=pg-pw\nMIGRATOR_PASSWORD=mig-pw\nAPP_PASSWORD=app-pw\n",
        encoding="utf-8",
    )
    loaded_none = PostgresTestSettings(_env_file=env_file_no_mon)
    assert loaded_none.monitor_password is None
