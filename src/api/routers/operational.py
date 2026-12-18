"""Operational API router for health probes."""

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from src.api.deployments import check_active_model_ready


def create_operational_router() -> APIRouter:
    """Create the Operational API router."""
    router = APIRouter(tags=["operational"])

    @router.get("/health/live")
    async def health_live() -> dict[str, str]:
        """Confirm the API worker process is responsive."""
        return {"status": "ok"}

    @router.get("/health/ready")
    async def health_ready(request: Request) -> JSONResponse:
        """Confirm PostgreSQL connectivity and a usable verified active model."""
        if not await check_active_model_ready(request.app, log_failure=False):
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "not_ready"},
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ready"},
        )

    return router
