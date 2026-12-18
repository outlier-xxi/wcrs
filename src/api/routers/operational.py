"""Operational API router for health probes."""

import asyncio

import sqlalchemy as sa
from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError


def create_operational_router() -> APIRouter:
    """Create the Operational API router."""
    router = APIRouter(tags=["operational"])

    @router.get("/health/live")
    async def health_live() -> dict[str, str]:
        """Confirm the API worker process is responsive."""
        return {"status": "ok"}

    @router.get("/health/ready")
    async def health_ready(request: Request) -> JSONResponse:
        """Confirm PostgreSQL connectivity using the application role."""
        engine = request.app.state.db_engine
        settings = request.app.state.settings
        try:
            async with (
                asyncio.timeout(settings.http_timeout),
                engine.connect() as conn,
            ):
                await conn.scalar(sa.select(1))
        except SQLAlchemyError, OSError, TimeoutError:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "not_ready"},
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ready"},
        )

    return router
