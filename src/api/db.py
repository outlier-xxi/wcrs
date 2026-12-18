"""Shared async PostgreSQL connection lifecycle and error-classification helpers."""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    InterfaceError,
    OperationalError,
)
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from src.api.errors import ApiError, ErrorCode
from src.common.settings import Settings

_TRANSIENT_SQLSTATE_CLASSES = ("08", "53", "57")


def _is_transient_db_error(exc: DBAPIError) -> bool:
    """Return True when a DBAPIError reflects connection, resource, or timeout failure."""
    sqlstate = getattr(exc.orig, "sqlstate", None)
    return isinstance(sqlstate, str) and sqlstate.startswith(
        _TRANSIENT_SQLSTATE_CLASSES
    )


def is_unique_violation(exc: IntegrityError) -> bool:
    """Return True when an IntegrityError corresponds to PostgreSQL SQLSTATE 23505."""
    return getattr(exc.orig, "sqlstate", None) == "23505"


@asynccontextmanager
async def db_connection(
    engine: AsyncEngine,
    settings: Settings,
    *,
    transactional: bool = False,
    deadline: float | None = None,
) -> AsyncIterator[AsyncConnection]:
    """Yield an async connection within the HTTP timeout budget, mapping outages to 503."""
    timeout = settings.http_timeout
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ApiError(ErrorCode.DATABASE_UNAVAILABLE)
        timeout = min(timeout, remaining)

    try:
        async with asyncio.timeout(timeout):
            if transactional:
                async with engine.begin() as conn:
                    yield conn
            else:
                async with engine.connect() as conn:
                    yield conn
    except (
        OperationalError,
        InterfaceError,
        SATimeoutError,
        OSError,
        TimeoutError,
    ) as exc:
        raise ApiError(ErrorCode.DATABASE_UNAVAILABLE) from exc
    except DBAPIError as exc:
        if _is_transient_db_error(exc):
            raise ApiError(ErrorCode.DATABASE_UNAVAILABLE) from exc
        raise
