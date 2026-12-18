"""Tests for service runtime and budget settings."""

import pytest
from pydantic import ValidationError

from src.common.settings import Settings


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
