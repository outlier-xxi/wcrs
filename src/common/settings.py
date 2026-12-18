"""Database configuration for local runs and containers."""

from pathlib import Path
from typing import Self

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class RuntimeSettings(BaseSettings):
    """Service metadata shared by the API, monitor and traffic generator."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "local"
    build_version: str = "0.1.0"


class DatabaseSettings(RuntimeSettings):
    """Shared database connection configuration."""

    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_name: str = "wcrs"
    db_user: str = "wcrs_app"
    db_password: SecretStr

    db_pool_size: int = Field(default=5, gt=0)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    db_statement_timeout: float = Field(default=2.0, gt=0, allow_inf_nan=False)

    @property
    def database_url(self) -> URL:
        """Build the asyncpg URL without interpolating secrets."""
        return URL.create(
            "postgresql+asyncpg",
            username=self.db_user,
            password=self.db_password.get_secret_value(),
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
        )


class Settings(DatabaseSettings):
    """Database and Service API runtime configuration."""

    service_name: str = "wcrs-api"
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)

    db_user: str = "wcrs_app"
    db_password: SecretStr = Field(
        validation_alias=AliasChoices("DB_PASSWORD", "APP_PASSWORD")
    )
    alembic_name: str = "wcrs"

    model_timeout: float = Field(default=2.0, gt=0, allow_inf_nan=False)
    http_timeout: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    model_recovery_interval: float = Field(default=5.0, gt=0, allow_inf_nan=False)


class MonitorSettings(DatabaseSettings):
    """Read-only drift monitor runtime and evaluation window configuration."""

    service_name: str = "wcrs-monitor"
    monitor_host: str = "127.0.0.1"
    monitor_port: int = Field(default=8001, ge=1, le=65535)

    db_user: str = "wcrs_monitor"
    db_password: SecretStr = Field(
        validation_alias=AliasChoices("DB_PASSWORD", "MONITOR_PASSWORD")
    )

    monitor_interval_seconds: float = Field(default=900.0, gt=0, allow_inf_nan=False)
    monitor_window_hours: float = Field(default=24.0, gt=0, allow_inf_nan=False)
    monitor_min_samples: int = Field(default=200, ge=1)
    monitor_psi_warning_threshold: float = Field(default=0.10, gt=0, allow_inf_nan=False)
    monitor_psi_high_threshold: float = Field(default=0.25, gt=0, allow_inf_nan=False)
    monitor_profiles_dir: Path = Field(default=Path("profiles"))

    @model_validator(mode="after")
    def _validate_psi_thresholds(self) -> Self:
        """Ensure the high PSI threshold exceeds the warning threshold."""
        if self.monitor_psi_high_threshold <= self.monitor_psi_warning_threshold:
            raise ValueError(
                "monitor_psi_high_threshold must be greater than monitor_psi_warning_threshold"
            )
        return self
