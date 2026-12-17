"""Database configuration for local runs and containers."""

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    """Connection settings for a single database role."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_name: str = "wcrs"
    db_user: str = "wcrs_app"
    db_password: SecretStr = Field(
        validation_alias=AliasChoices("DB_PASSWORD", "APP_PASSWORD")
    )
    alembic_name: str = "wcrs"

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
