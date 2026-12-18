"""FastAPI application and background scheduler for the drift monitor service."""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from src.common.log import configure_logging, logger
from src.common.settings import MonitorSettings
from src.db.engine import create_db_engine
from src.monitoring.baselines import BaselineError, BaselineStore
from src.monitoring.drift import evaluate_window_drift
from src.monitoring.metrics import CONTENT_TYPE_LATEST, MonitorMetrics
from src.monitoring.predictions import evaluate_prediction_drift
from src.monitoring.profiles import ProfileError, ProfileStore
from src.monitoring.readiness import evaluate_window_readiness


async def evaluate_once(app: FastAPI) -> bool:
    """Run one read-only PostgreSQL readiness and drift evaluation cycle."""
    settings: MonitorSettings = app.state.settings
    metrics: MonitorMetrics = app.state.metrics
    profile_store: ProfileStore = app.state.profile_store
    baseline_store: BaselineStore = app.state.baseline_store
    started = time.monotonic()

    try:
        async with app.state.db_engine.connect() as conn:
            snapshot = await evaluate_window_readiness(
                conn,
                window=timedelta(hours=settings.monitor_window_hours),
                min_samples=settings.monitor_min_samples,
            )
            drift_snapshot = await evaluate_window_drift(
                conn,
                snapshot=snapshot,
                profile_store=profile_store,
                psi_warning_threshold=settings.monitor_psi_warning_threshold,
            )
            prediction_metrics = await evaluate_prediction_drift(
                conn,
                snapshot=snapshot,
                baseline_store=baseline_store,
            )
    except (
        SQLAlchemyError,
        ProfileError,
        BaselineError,
        OSError,
        TimeoutError,
        ValueError,
        RuntimeError,
    ) as exc:
        elapsed = max(0.0, time.monotonic() - started)
        metrics.record_failure(duration_seconds=elapsed)
        app.state.evaluation_ok = False
        logger.error(
            "monitor_evaluation_failed",
            exc_info=exc,
            duration_ms=round(elapsed * 1000, 3),
        )
        return False

    elapsed = max(0.0, time.monotonic() - started)
    metrics.record_success(
        snapshot,
        succeeded_at=time.time(),
        duration_seconds=elapsed,
        feature_metrics=drift_snapshot.feature_metrics,
        drifted_feature_shares=drift_snapshot.drifted_feature_shares,
        prediction_metrics=prediction_metrics,
    )
    app.state.evaluation_ok = True
    active_ids = [str(d.deployment_id) for d in snapshot.deployments if d.is_active]
    logger.info(
        "monitor_evaluation_succeeded",
        deployments=len(snapshot.deployments),
        ready_deployments=sum(1 for d in snapshot.deployments if d.is_ready),
        feature_metrics=len(drift_snapshot.feature_metrics),
        drifted_feature_shares=len(drift_snapshot.drifted_feature_shares),
        prediction_metrics=len(prediction_metrics),
        active_deployment_id=active_ids[0] if active_ids else None,
        duration_ms=round(elapsed * 1000, 3),
    )
    return True


async def run_evaluation_loop(app: FastAPI) -> None:
    """Periodically evaluate window readiness on the configured interval."""
    settings: MonitorSettings = app.state.settings
    while True:
        await asyncio.sleep(settings.monitor_interval_seconds)
        await evaluate_once(app)


def create_monitor_app(settings: MonitorSettings | None = None) -> FastAPI:
    """Build the drift monitor ASGI app with cached /metrics and background polling."""
    resolved_settings = settings or MonitorSettings()
    configure_logging(
        service=resolved_settings.service_name,
        environment=resolved_settings.environment,
        build_version=resolved_settings.build_version,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Initialize read-only DB pool, run initial evaluation, and manage loop."""
        engine = create_db_engine(resolved_settings)
        app.state.settings = resolved_settings
        app.state.db_engine = engine
        app.state.evaluation_ok = False
        app.state.metrics.configure(
            min_samples=resolved_settings.monitor_min_samples,
            window_seconds=resolved_settings.monitor_window_hours * 3600.0,
            interval_seconds=resolved_settings.monitor_interval_seconds,
            psi_warning_threshold=resolved_settings.monitor_psi_warning_threshold,
            psi_high_threshold=resolved_settings.monitor_psi_high_threshold,
        )
        await evaluate_once(app)
        eval_task = asyncio.create_task(run_evaluation_loop(app))
        app.state.eval_task = eval_task
        logger.info(
            "monitor_started",
            service=resolved_settings.service_name,
            environment=resolved_settings.environment,
            build_version=resolved_settings.build_version,
            monitor_interval_seconds=resolved_settings.monitor_interval_seconds,
            monitor_window_hours=resolved_settings.monitor_window_hours,
            monitor_min_samples=resolved_settings.monitor_min_samples,
        )
        try:
            yield
        finally:
            eval_task.cancel()
            with suppress(asyncio.CancelledError):
                await eval_task
            await engine.dispose()
            logger.info(
                "monitor_stopped",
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
    app.state.settings = resolved_settings
    app.state.metrics = MonitorMetrics()
    app.state.profile_store = ProfileStore(resolved_settings.monitor_profiles_dir)
    app.state.baseline_store = BaselineStore(resolved_settings.monitor_profiles_dir)
    app.state.evaluation_ok = False

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        """Confirm the monitor worker process is responsive."""
        return {"status": "ok"}

    @app.get("/health/ready")
    async def health_ready(request: Request) -> JSONResponse:
        """Confirm the most recent monitor evaluation succeeded."""
        if not getattr(request.app.state, "evaluation_ok", False):
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "not_ready"},
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ready"},
        )

    @app.get(
        "/metrics",
        responses={status.HTTP_200_OK: {"content": {CONTENT_TYPE_LATEST: {}}}},
    )
    async def prometheus_metrics(request: Request) -> Response:
        """Serve cached Prometheus metrics without triggering database queries."""
        metrics: MonitorMetrics = request.app.state.metrics
        return Response(content=metrics.render_latest(), media_type=CONTENT_TYPE_LATEST)

    return app
