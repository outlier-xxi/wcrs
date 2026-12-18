"""Prometheus metrics registry and HTTP ASGI middleware for the Service API."""

import time

from fastapi import FastAPI
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.routing import BaseRoute, Match, Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_HTTP_DURATION_BUCKETS_MS: tuple[float, ...] = (
    1,
    2.5,
    5,
    10,
    25,
    50,
    75,
    100,
    150,
    250,
    500,
    750,
    1000,
    1500,
    2000,
    3000,
    5000,
)
_SCORING_DURATION_BUCKETS_MS: tuple[float, ...] = (
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1,
    2.5,
    5,
    10,
    15,
    25,
    50,
    75,
    100,
    150,
    250,
    500,
    750,
    1000,
    1500,
    2000,
)

HTTP_DURATION_BUCKETS_SECONDS: tuple[float, ...] = tuple(
    ms / 1000 for ms in _HTTP_DURATION_BUCKETS_MS
)
SCORING_DURATION_BUCKETS_SECONDS: tuple[float, ...] = tuple(
    ms / 1000 for ms in _SCORING_DURATION_BUCKETS_MS
)

_STANDARD_HTTP_METHODS: frozenset[str] = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
)
_UNMATCHED_ROUTE = "unmatched"


class ServiceMetrics:
    """Per-app Prometheus metrics backed by an isolated CollectorRegistry."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.http_requests_total = Counter(
            "wcrs_http_requests_total",
            "Total HTTP requests processed.",
            ("method", "route", "status_code"),
            registry=self.registry,
        )
        self.http_request_duration_seconds = Histogram(
            "wcrs_http_request_duration_seconds",
            "End-to-end HTTP request duration in seconds.",
            ("method", "route"),
            buckets=HTTP_DURATION_BUCKETS_SECONDS,
            registry=self.registry,
        )
        self.http_requests_in_progress = Gauge(
            "wcrs_http_requests_in_progress",
            "HTTP requests currently in progress.",
            ("method", "route"),
            registry=self.registry,
        )
        self.scoring_attempts_total = Counter(
            "wcrs_scoring_attempts_total",
            "Live scoring attempts by source system and outcome status.",
            ("source_system", "status"),
            registry=self.registry,
        )
        self.scoring_duration_seconds = Histogram(
            "wcrs_scoring_duration_seconds",
            "Model input preparation, prediction, and output validation duration in seconds.",
            ("status",),
            buckets=SCORING_DURATION_BUCKETS_SECONDS,
            registry=self.registry,
        )
        self.predictions_total = Counter(
            "wcrs_predictions_total",
            "Committed live predictions by source system and risk label.",
            ("source_system", "risk_label"),
            registry=self.registry,
        )
        self.scoring_errors_total = Counter(
            "wcrs_scoring_errors_total",
            "Failed live scoring attempts by source system and error code.",
            ("source_system", "error_code"),
            registry=self.registry,
        )
        self.idempotency_replays_total = Counter(
            "wcrs_idempotency_replays_total",
            "Idempotent live scoring replays returning stored predictions.",
            ("source_system",),
            registry=self.registry,
        )
        self.raw_predictions_total = Counter(
            "wcrs_raw_predictions_total",
            "Raw predictions evaluated by outcome status.",
            ("status",),
            registry=self.registry,
        )
        self.active_model_info = Gauge(
            "wcrs_active_model_info",
            "Active model version and deployment currently served by this instance.",
            ("model_version", "deployment_id"),
            registry=self.registry,
        )

    def set_active_model(self, *, model_version: str, deployment_id: str) -> None:
        """Retire any prior active-model labelsets and export the current deployment."""
        self.active_model_info.clear()
        self.active_model_info.labels(
            model_version=model_version,
            deployment_id=deployment_id,
        ).set(1)

    def clear_active_model(self) -> None:
        """Clear exported active-model labelsets when the instance is unready."""
        self.active_model_info.clear()

    def record_raw_prediction(self, *, status: str) -> None:
        """Record one raw prediction outcome without touching live scoring metrics."""
        self.raw_predictions_total.labels(status=status).inc()

    def record_scoring_success(
        self,
        *,
        source_system: str,
        risk_label: str,
        duration_seconds: float,
        committed_here: bool,
    ) -> None:
        """Record live scoring duration and, when committed here, attempt and prediction counts."""
        self.scoring_duration_seconds.labels(status="success").observe(
            max(0.0, duration_seconds)
        )
        if committed_here:
            self.scoring_attempts_total.labels(
                source_system=source_system,
                status="success",
            ).inc()
            self.predictions_total.labels(
                source_system=source_system,
                risk_label=risk_label,
            ).inc()

    def record_scoring_error(
        self,
        *,
        source_system: str,
        error_code: str,
        duration_seconds: float,
    ) -> None:
        """Record a failed live scoring attempt, duration, and error code."""
        self.scoring_duration_seconds.labels(status="error").observe(
            max(0.0, duration_seconds)
        )
        self.scoring_attempts_total.labels(
            source_system=source_system,
            status="error",
        ).inc()
        self.scoring_errors_total.labels(
            source_system=source_system,
            error_code=error_code,
        ).inc()

    def record_idempotency_replay(self, *, source_system: str) -> None:
        """Record an idempotent replay returning a stored prediction."""
        self.idempotency_replays_total.labels(source_system=source_system).inc()

    def render_latest(self) -> bytes:
        """Serialize this registry in Prometheus text exposition format."""
        return generate_latest(self.registry)


def get_app_metrics(app: object) -> ServiceMetrics | None:
    """Return the ServiceMetrics instance attached to app.state when present."""
    state = getattr(app, "state", None)
    metrics = getattr(state, "metrics", None)
    if isinstance(metrics, ServiceMetrics):
        return metrics
    return None


def _normalize_http_method(raw_method: object) -> str:
    """Bound HTTP method labels to standard methods or OTHER."""
    method = str(raw_method or "").upper()
    if method in _STANDARD_HTTP_METHODS:
        return method
    return "OTHER"


def _match_route_template(
    routes: list[BaseRoute],
    scope: Scope,
    prefix: str = "",
) -> str | None:
    """Resolve the matching bounded route template for an ASGI HTTP scope."""
    for route in routes:
        effective_contexts = getattr(route, "effective_route_contexts", None)
        if callable(effective_contexts):
            for ctx in effective_contexts():
                match, _ = ctx.matches(scope)
                if match == Match.FULL:
                    path = getattr(ctx, "path_format", None) or getattr(
                        ctx, "path", None
                    )
                    if isinstance(path, str):
                        return f"{prefix}{path}"
            continue

        match, child_scope = route.matches(scope)
        if isinstance(route, Mount) and match in (Match.FULL, Match.PARTIAL):
            nested_scope = {**scope, **child_scope}
            nested_path = _match_route_template(
                list(route.routes),
                nested_scope,
                prefix=f"{prefix}{route.path}",
            )
            if nested_path is not None:
                return nested_path
        elif match == Match.FULL:
            path = getattr(route, "path_format", None) or getattr(
                route, "path", None
            )
            if isinstance(path, str):
                return f"{prefix}{path}"
    return None


def _resolve_route_template(scope: Scope) -> str:
    """Return the matched FastAPI route template or 'unmatched'."""
    app = scope.get("app")
    routes = getattr(app, "routes", None)
    if isinstance(routes, list):
        matched = _match_route_template(routes, scope)
        if matched is not None:
            return matched
    return _UNMATCHED_ROUTE


class HttpMetricsMiddleware:
    """Record bounded end-to-end HTTP counts, durations, and in-flight requests."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        metrics = get_app_metrics(scope.get("app"))
        if metrics is None:
            await self.app(scope, receive, send)
            return

        method = _normalize_http_method(scope.get("method"))
        route = _resolve_route_template(scope)
        metrics.http_requests_in_progress.labels(method=method, route=route).inc()
        started = time.monotonic()
        status_code = 500

        async def send_with_status(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        finally:
            elapsed = max(0.0, time.monotonic() - started)
            metrics.http_requests_in_progress.labels(method=method, route=route).dec()
            metrics.http_requests_total.labels(
                method=method,
                route=route,
                status_code=str(status_code),
            ).inc()
            metrics.http_request_duration_seconds.labels(
                method=method,
                route=route,
            ).observe(elapsed)


def install_metrics_middleware(app: FastAPI) -> None:
    """Install the HTTP metrics middleware on the outermost ASGI layer."""
    if not any(m.cls is HttpMetricsMiddleware for m in app.user_middleware):
        app.add_middleware(HttpMetricsMiddleware)
    app.middleware_stack = None


__all__ = [
    "CONTENT_TYPE_LATEST",
    "HTTP_DURATION_BUCKETS_SECONDS",
    "SCORING_DURATION_BUCKETS_SECONDS",
    "HttpMetricsMiddleware",
    "ServiceMetrics",
    "get_app_metrics",
    "install_metrics_middleware",
]
