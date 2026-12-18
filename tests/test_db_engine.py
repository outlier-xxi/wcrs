"""Tests for async database engine configuration and pool/statement timeouts."""

import asyncio
import os

import pytest
import sqlalchemy as sa

from src.common.settings import Settings
from src.db.engine import create_db_engine


def test_create_db_engine_uses_settings_and_hides_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configure application role, pool sizing, timeout, and parameter redaction."""
    monkeypatch.setenv("DB_PASSWORD", "super-secret-value")
    settings = Settings(
        _env_file=None,
        db_pool_size=3,
        db_max_overflow=4,
        db_pool_timeout=0.5,
        db_statement_timeout=1.25,
    )
    engine = create_db_engine(settings)
    try:
        assert engine.url.username == "wcrs_app"
        assert engine.sync_engine.hide_parameters is True
        assert engine.sync_engine.pool.size() == 3
        assert engine.sync_engine.pool._max_overflow == 4
        assert engine.sync_engine.pool._timeout == 0.5
    finally:
        asyncio.run(engine.dispose())


@pytest.mark.skipif(
    os.environ.get("WCRS_TEST_POSTGRES") != "1",
    reason="Requires a seeded PostgreSQL 18 Compose test database",
)
def test_engine_connects_as_app_role_and_enforces_timeouts() -> None:
    """Verify wcrs_app role, statement_timeout, and pool_timeout against PostgreSQL."""

    async def run() -> None:
        base = Settings()
        settings = base.model_copy(
            update={
                "db_pool_size": 1,
                "db_max_overflow": 0,
                "db_pool_timeout": 0.05,
                "db_statement_timeout": 0.05,
            }
        )
        engine = create_db_engine(settings)
        try:
            async with engine.connect() as conn:
                current_user = await conn.scalar(sa.select(sa.func.current_user()))
                statement_timeout = await conn.scalar(
                    sa.select(sa.func.current_setting("statement_timeout"))
                )
                assert current_user == "wcrs_app"
                assert statement_timeout == "50ms"

                with pytest.raises(sa.exc.DBAPIError, match="statement timeout"):
                    await conn.execute(sa.select(sa.func.pg_sleep(0.25)))

            async with engine.connect():
                with pytest.raises(sa.exc.TimeoutError):
                    async with engine.connect():
                        pass
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.anyio
async def test_db_connection_rejects_expired_deadline_without_opening_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raise DATABASE_UNAVAILABLE immediately when the HTTP deadline has already expired."""
    import time

    from src.api.db import db_connection
    from src.api.errors import ApiError, ErrorCode

    monkeypatch.setenv("DB_PASSWORD", "super-secret-value")
    settings = Settings(_env_file=None, http_timeout=5.0)

    class _FailIfOpenedEngine:
        def connect(self) -> object:
            raise AssertionError("connect() should not be called after deadline expiry")

        def begin(self) -> object:
            raise AssertionError("begin() should not be called after deadline expiry")

    with pytest.raises(ApiError) as exc_info:
        async with db_connection(
            _FailIfOpenedEngine(),  # type: ignore[arg-type]
            settings,
            deadline=time.monotonic() - 0.01,
        ):
            pass

    assert exc_info.value.code is ErrorCode.DATABASE_UNAVAILABLE
