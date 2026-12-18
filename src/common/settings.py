"""Database configuration for local runs and containers."""

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    """Database and service runtime configuration."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    service_name: str = "wcrs-api"
    environment: str = "local"
    build_version: str = "0.1.0"
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)

    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_name: str = "wcrs"
    db_user: str = "wcrs_app"
    db_password: SecretStr = Field(
        validation_alias=AliasChoices("DB_PASSWORD", "APP_PASSWORD")
    )
    alembic_name: str = "wcrs"

    db_pool_size: int = Field(default=5, gt=0)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    db_statement_timeout: float = Field(default=2.0, gt=0, allow_inf_nan=False)
    model_timeout: float = Field(default=2.0, gt=0, allow_inf_nan=False)
    http_timeout: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    model_recovery_interval: float = Field(default=5.0, gt=0, allow_inf_nan=False)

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
