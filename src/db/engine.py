"""Async PostgreSQL engine and connection pool factory."""

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from src.common.settings import DatabaseSettings


def create_db_engine(settings: DatabaseSettings) -> AsyncEngine:
    """Create an async SQLAlchemy engine configured from runtime settings."""
    statement_timeout_ms = max(1, round(settings.db_statement_timeout * 1000))
    return create_async_engine(
        settings.database_url,
        hide_parameters=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout,
        pool_pre_ping=True,
        connect_args={
            "server_settings": {
                "statement_timeout": f"{statement_timeout_ms}ms",
            },
        },
    )
