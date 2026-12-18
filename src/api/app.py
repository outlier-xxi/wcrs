"""FastAPI application factory, lifespan management, and OpenAPI surfaces."""

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.routing import BaseRoute

from src.api.deployments import check_active_model_ready, run_model_recovery_loop
from src.api.errors import install_error_handlers
from src.api.metrics import ServiceMetrics, install_metrics_middleware
from src.api.routers.business import create_business_router
from src.api.routers.operational import create_operational_router
from src.api.routers.scoring import create_scoring_router
from src.common.log import configure_logging, logger
from src.common.settings import Settings
from src.db.engine import create_db_engine
from src.scoring.cache import ModelVersionCache


def _register_openapi_surface(
    app: FastAPI,
    *,
    title: str,
    version: str,
    base_path: str,
    routes: Sequence[BaseRoute],
    docs_paths: Sequence[str] | None = None,
) -> None:
    """Register isolated OpenAPI JSON and Swagger UI routes for one API group."""
    prefix = base_path.rstrip("/")
    openapi_path = f"{prefix}/openapi.json"
    resolved_docs_paths = docs_paths if docs_paths is not None else (f"{prefix}/docs",)
    cached_schema: dict[str, Any] | None = None

    @app.get(openapi_path, include_in_schema=False)
    async def openapi_schema() -> JSONResponse:
        """Serve the cached OpenAPI schema JSON for this API surface."""
        nonlocal cached_schema
        if cached_schema is None:
            cached_schema = get_openapi(
                title=title,
                version=version,
                routes=routes,
            )
        return JSONResponse(cached_schema)

    async def swagger_ui() -> HTMLResponse:
        """Serve the Swagger UI page bound to this API surface's OpenAPI schema."""
        return get_swagger_ui_html(
            openapi_url=openapi_path,
            title=f"{title} - Swagger UI",
        )

    for docs_path in resolved_docs_paths:
        app.add_api_route(
            docs_path,
            swagger_ui,
            methods=["GET"],
            include_in_schema=False,
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI service with lifespan-managed PostgreSQL pool."""
    resolved_settings = settings or Settings()
    configure_logging(
        service=resolved_settings.service_name,
        environment=resolved_settings.environment,
        build_version=resolved_settings.build_version,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Initialize the DB pool, model readiness state, and background recovery loop."""
        engine = create_db_engine(resolved_settings)
        app.state.settings = resolved_settings
        app.state.db_engine = engine
        app.state.model_cache = ModelVersionCache(maxsize=5)
        app.state.model_ready = False
        await check_active_model_ready(app, log_failure=True)
        recovery_task = asyncio.create_task(run_model_recovery_loop(app))
        app.state.recovery_task = recovery_task
        logger.info(
            "service_started",
            service=resolved_settings.service_name,
            environment=resolved_settings.environment,
            build_version=resolved_settings.build_version,
        )
        try:
            yield
        finally:
            recovery_task.cancel()
            with suppress(asyncio.CancelledError):
                await recovery_task
            await engine.dispose()
            logger.info(
                "service_stopped",
                service=resolved_settings.service_name,
                environment=resolved_settings.environment,
                build_version=resolved_settings.build_version,
            )

    app = FastAPI(
        title=resolved_settings.service_name,
        version=resolved_settings.build_version,
        lifespan=lifespan,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.state.metrics = ServiceMetrics()

    business_router = create_business_router()
    scoring_router = create_scoring_router()
    operational_router = create_operational_router()

    app.include_router(business_router)
    app.include_router(scoring_router)
    app.include_router(operational_router)

    _register_openapi_surface(
        app,
        title="Working Capital Risk Scoring - Business API",
        version=resolved_settings.build_version,
        base_path="/api/v1/business",
        routes=business_router.routes,
    )
    _register_openapi_surface(
        app,
        title="Working Capital Risk Scoring - Scoring API",
        version=resolved_settings.build_version,
        base_path="/api/v1/scoring",
        routes=scoring_router.routes,
    )
    _register_openapi_surface(
        app,
        title="Working Capital Risk Scoring - Operational API",
        version=resolved_settings.build_version,
        base_path="",
        routes=operational_router.routes,
        docs_paths=("/operational/docs",),
    )
    _register_openapi_surface(
        app,
        title="Working Capital Risk Scoring - All APIs",
        version=resolved_settings.build_version,
        base_path="/all",
        routes=[
            *business_router.routes,
            *scoring_router.routes,
            *operational_router.routes,
        ],
        docs_paths=("/docs", "/all/docs"),
    )

    install_error_handlers(app)
    install_metrics_middleware(app)

    return app
