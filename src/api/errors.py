"""Central error catalogue and HTTP error definitions for the Service API."""

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from types import MappingProxyType
from typing import Any
from uuid import UUID, uuid7

import structlog
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.api.schemas import ErrorDetail, ErrorResponse
from src.common.log import logger


class ErrorCode(StrEnum):
    """Stable error codes shared across HTTP responses, persistence, logs, and metrics."""

    VALIDATION_ERROR = "VALIDATION_ERROR"
    COMPANY_NOT_FOUND = "COMPANY_NOT_FOUND"
    COMPANY_DETAILS_MISSING = "COMPANY_DETAILS_MISSING"
    UNSUPPORTED_CURRENCY = "UNSUPPORTED_CURRENCY"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    MODEL_INPUT_INVALID = "MODEL_INPUT_INVALID"
    MODEL_EXECUTION_FAILED = "MODEL_EXECUTION_FAILED"
    MODEL_TIMEOUT = "MODEL_TIMEOUT"
    MODEL_OUTPUT_INVALID = "MODEL_OUTPUT_INVALID"
    DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
    COMPANY_ALREADY_EXISTS = "COMPANY_ALREADY_EXISTS"
    COMPANY_DETAILS_NOT_FOUND = "COMPANY_DETAILS_NOT_FOUND"
    COMPANY_DETAILS_NOT_EFFECTIVE = "COMPANY_DETAILS_NOT_EFFECTIVE"
    INVALID_REGION = "INVALID_REGION"
    INVALID_SECTOR = "INVALID_SECTOR"
    SUBMISSION_NOT_FOUND = "SUBMISSION_NOT_FOUND"
    RESULT_NOT_FOUND = "RESULT_NOT_FOUND"
    MODEL_NOT_FOUND = "MODEL_NOT_FOUND"
    MODEL_VERSION_NOT_FOUND = "MODEL_VERSION_NOT_FOUND"
    MODEL_DEPLOYMENT_NOT_FOUND = "MODEL_DEPLOYMENT_NOT_FOUND"
    UNSUPPORTED_MODEL_IMPLEMENTATION = "UNSUPPORTED_MODEL_IMPLEMENTATION"
    INVALID_MODEL_PARAMETERS = "INVALID_MODEL_PARAMETERS"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    MODEL_ALREADY_EXISTS = "MODEL_ALREADY_EXISTS"
    ACTIVE_DEPLOYMENT_CHANGED = "ACTIVE_DEPLOYMENT_CHANGED"
    APPLICATION_COMPANY_CONFLICT = "APPLICATION_COMPANY_CONFLICT"
    INCOMPATIBLE_MODEL_IMPLEMENTATION = "INCOMPATIBLE_MODEL_IMPLEMENTATION"
    MODEL_INTEGRITY_CHECK_FAILED = "MODEL_INTEGRITY_CHECK_FAILED"
    MODEL_SMOKE_TEST_FAILED = "MODEL_SMOKE_TEST_FAILED"
    MODEL_LOADING_FAILED = "MODEL_LOADING_FAILED"


@dataclass(frozen=True)
class ErrorDefinition:
    """Immutable specification of a single error code."""

    code: ErrorCode
    http_status: int
    retryable: bool
    error_message: str


_CATALOGUE_ENTRIES: tuple[ErrorDefinition, ...] = (
    ErrorDefinition(
        code=ErrorCode.VALIDATION_ERROR,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="Request validation failed.",
    ),
    ErrorDefinition(
        code=ErrorCode.COMPANY_NOT_FOUND,
        http_status=status.HTTP_404_NOT_FOUND,
        retryable=False,
        error_message="Company does not exist.",
    ),
    ErrorDefinition(
        code=ErrorCode.COMPANY_DETAILS_MISSING,
        http_status=status.HTTP_409_CONFLICT,
        retryable=False,
        error_message="No financial snapshot is effective for this company.",
    ),
    ErrorDefinition(
        code=ErrorCode.UNSUPPORTED_CURRENCY,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="Only EUR is supported.",
    ),
    ErrorDefinition(
        code=ErrorCode.IDEMPOTENCY_CONFLICT,
        http_status=status.HTTP_409_CONFLICT,
        retryable=False,
        error_message="This idempotency key was already used with different request data.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_UNAVAILABLE,
        http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
        retryable=True,
        error_message="No model is currently deployed.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_INPUT_INVALID,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="The financial data does not meet the model's input requirements.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_EXECUTION_FAILED,
        http_status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        retryable=False,
        error_message="The model could not complete the assessment.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_TIMEOUT,
        http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
        retryable=True,
        error_message="Scoring exceeded the execution time limit.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_OUTPUT_INVALID,
        http_status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        retryable=False,
        error_message="The model returned an invalid prediction.",
    ),
    ErrorDefinition(
        code=ErrorCode.DATABASE_UNAVAILABLE,
        http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
        retryable=True,
        error_message="The database is temporarily unavailable.",
    ),
    ErrorDefinition(
        code=ErrorCode.COMPANY_ALREADY_EXISTS,
        http_status=status.HTTP_409_CONFLICT,
        retryable=False,
        error_message="A company with this tax ID already exists.",
    ),
    ErrorDefinition(
        code=ErrorCode.COMPANY_DETAILS_NOT_FOUND,
        http_status=status.HTTP_404_NOT_FOUND,
        retryable=False,
        error_message="Financial snapshot does not exist for this company.",
    ),
    ErrorDefinition(
        code=ErrorCode.COMPANY_DETAILS_NOT_EFFECTIVE,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="Financial snapshot is not yet effective.",
    ),
    ErrorDefinition(
        code=ErrorCode.INVALID_REGION,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="Region code is unknown.",
    ),
    ErrorDefinition(
        code=ErrorCode.INVALID_SECTOR,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="Sector code is unknown.",
    ),
    ErrorDefinition(
        code=ErrorCode.SUBMISSION_NOT_FOUND,
        http_status=status.HTTP_404_NOT_FOUND,
        retryable=False,
        error_message="Scoring submission does not exist.",
    ),
    ErrorDefinition(
        code=ErrorCode.RESULT_NOT_FOUND,
        http_status=status.HTTP_404_NOT_FOUND,
        retryable=False,
        error_message="Scoring result does not exist.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_NOT_FOUND,
        http_status=status.HTTP_404_NOT_FOUND,
        retryable=False,
        error_message="Model does not exist.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_VERSION_NOT_FOUND,
        http_status=status.HTTP_404_NOT_FOUND,
        retryable=False,
        error_message="Model version does not exist.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_DEPLOYMENT_NOT_FOUND,
        http_status=status.HTTP_404_NOT_FOUND,
        retryable=False,
        error_message="Model deployment does not exist.",
    ),
    ErrorDefinition(
        code=ErrorCode.UNSUPPORTED_MODEL_IMPLEMENTATION,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="Model implementation is unsupported.",
    ),
    ErrorDefinition(
        code=ErrorCode.INVALID_MODEL_PARAMETERS,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="Model parameters are invalid.",
    ),
    ErrorDefinition(
        code=ErrorCode.INTERNAL_ERROR,
        http_status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        retryable=False,
        error_message="An unexpected error occurred.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_ALREADY_EXISTS,
        http_status=status.HTTP_409_CONFLICT,
        retryable=False,
        error_message="A model with this name already exists.",
    ),
    ErrorDefinition(
        code=ErrorCode.ACTIVE_DEPLOYMENT_CHANGED,
        http_status=status.HTTP_409_CONFLICT,
        retryable=False,
        error_message="The active deployment changed. Review it before deploying again.",
    ),
    ErrorDefinition(
        code=ErrorCode.APPLICATION_COMPANY_CONFLICT,
        http_status=status.HTTP_409_CONFLICT,
        retryable=False,
        error_message="This application already belongs to a different company.",
    ),
    ErrorDefinition(
        code=ErrorCode.INCOMPATIBLE_MODEL_IMPLEMENTATION,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="This service cannot run the selected model version.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_INTEGRITY_CHECK_FAILED,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="The stored model failed its integrity check.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_SMOKE_TEST_FAILED,
        http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        retryable=False,
        error_message="The candidate failed its test prediction.",
    ),
    ErrorDefinition(
        code=ErrorCode.MODEL_LOADING_FAILED,
        http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
        retryable=True,
        error_message="The selected model could not be loaded.",
    ),
)

ERROR_CATALOGUE: MappingProxyType[ErrorCode, ErrorDefinition] = MappingProxyType(
    {entry.code: entry for entry in _CATALOGUE_ENTRIES}
)


class ApiError(Exception):
    """Domain error mapped to the central HTTP error catalogue."""

    def __init__(
        self,
        code: ErrorCode,
        *,
        details: Sequence[ErrorDetail] = (),
        retryable: bool | None = None,
    ) -> None:
        definition = ERROR_CATALOGUE[code]
        self.definition = definition
        self.code = definition.code
        self.http_status = definition.http_status
        self.error_message = definition.error_message
        self.retryable = retryable if retryable is not None else definition.retryable
        self.details: tuple[ErrorDetail, ...] = tuple(details)
        super().__init__(self.error_message)


REQUEST_ID_HEADER = "X-Request-ID"
_QUIET_OPERATIONAL_ROUTES = frozenset({"/health/live", "/health/ready", "/metrics"})


def _resolve_route_template(scope: Scope) -> str:
    """Return the matched Starlette/FastAPI route template or 'unmatched'."""
    fastapi_scope = scope.get("fastapi")
    if isinstance(fastapi_scope, Mapping):
        effective_ctx = fastapi_scope.get("effective_route_context")
        path_format = getattr(effective_ctx, "path_format", None)
        if isinstance(path_format, str) and path_format:
            root_path = scope.get("root_path", "")
            if (
                isinstance(root_path, str)
                and root_path
                and not path_format.startswith(root_path)
            ):
                return f"{root_path.rstrip('/')}{path_format}"
            return path_format
    route = scope.get("route")
    path = getattr(route, "path", None)
    if not isinstance(path, str) or not path:
        return "unmatched"
    root_path = scope.get("root_path", "")
    if isinstance(root_path, str) and root_path and not path.startswith(root_path):
        return f"{root_path.rstrip('/')}{path}"
    return path


def get_request_id(request: Request) -> UUID:
    """Return the request UUIDv7 from request state, generating one if missing."""
    existing = getattr(request.state, "request_id", None)
    if isinstance(existing, UUID):
        return existing
    generated = uuid7()
    request.state.request_id = generated
    return generated


class RequestIDMiddleware:
    """Bind request_id, echo X-Request-ID, and emit one http_request_completed log."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        request_id = state.get("request_id")
        if not isinstance(request_id, UUID):
            request_id = uuid7()
            state["request_id"] = request_id

        owns_request = not state.get("_wcrs_request_active", False)
        if not owns_request:
            await self.app(scope, receive, send)
            return

        state["_wcrs_request_active"] = True
        request_id_str = str(request_id)
        started = time.monotonic()
        status_code = 500

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id_str)

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id_str
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            try:
                route_path = _resolve_route_template(scope)
                if not (
                    route_path in _QUIET_OPERATIONAL_ROUTES and status_code < 400
                ):
                    duration_ms = round((time.monotonic() - started) * 1000, 3)
                    log_fields: dict[str, Any] = {
                        "route": route_path,
                        "method": scope.get("method", "UNKNOWN"),
                        "status_code": status_code,
                        "duration_ms": duration_ms,
                    }
                    error_code = state.get("error_code")
                    if error_code is not None:
                        log_fields["error_code"] = str(error_code)
                    logger.info("http_request_completed", **log_fields)
            finally:
                structlog.contextvars.clear_contextvars()


def _build_error_response(
    *,
    request: Request,
    status_code: int,
    error_code: str,
    error_message: str,
    retryable: bool,
    details: Sequence[ErrorDetail] = (),
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Build a standardized JSON error response with X-Request-ID."""
    request_id = get_request_id(request)
    request.state.error_code = str(error_code)
    payload = ErrorResponse(
        error_code=error_code,
        error_message=error_message,
        request_id=request_id,
        retryable=retryable,
        details=list(details),
    )
    response_headers = dict(headers) if headers else {}
    response_headers[REQUEST_ID_HEADER] = str(request_id)
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(mode="json"),
        headers=response_headers,
    )


async def _handle_api_error(request: Request, exc: Exception) -> JSONResponse:
    """Serialize a domain ApiError into the standardized JSON error payload."""
    assert isinstance(exc, ApiError)
    return _build_error_response(
        request=request,
        status_code=exc.http_status,
        error_code=exc.code,
        error_message=exc.error_message,
        retryable=exc.retryable,
        details=exc.details,
    )


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    """Convert Starlette routing/HTTP exceptions into standardized error JSON."""
    assert isinstance(exc, StarletteHTTPException)
    try:
        http_status = HTTPStatus(exc.status_code)
        error_code = http_status.name
        error_message = http_status.phrase
    except ValueError:
        error_code = f"HTTP_{exc.status_code}"
        error_message = "HTTP request failed."
    if exc.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT:
        definition = ERROR_CATALOGUE[ErrorCode.VALIDATION_ERROR]
        error_code = definition.code
        error_message = definition.error_message
    elif exc.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR:
        definition = ERROR_CATALOGUE[ErrorCode.INTERNAL_ERROR]
        error_code = definition.code
        error_message = definition.error_message
    return _build_error_response(
        request=request,
        status_code=exc.status_code,
        error_code=error_code,
        error_message=error_message,
        retryable=exc.status_code in {502, 503, 504},
        headers=exc.headers,
    )


_VALIDATION_ERROR_MAP: MappingProxyType[str, tuple[str, str]] = MappingProxyType(
    {
        "extra_forbidden": ("UNKNOWN_FIELD", "Unknown field is not permitted."),
        "missing": ("FIELD_REQUIRED", "Field is required."),
        "json_invalid": ("INVALID_JSON", "Request body must be valid JSON."),
        "model_attributes_type": ("INVALID_OBJECT", "Value must be a JSON object."),
        "model_type": ("INVALID_OBJECT", "Value must be a JSON object."),
        "dict_type": ("INVALID_OBJECT", "Value must be a JSON object."),
        "list_type": ("INVALID_LIST", "Value must be a list."),
        "greater_than_equal": (
            "VALUE_TOO_SMALL",
            "Value is below the minimum allowed.",
        ),
        "less_than": ("VALUE_TOO_LARGE", "Value exceeds the maximum allowed."),
        "less_than_equal": (
            "VALUE_TOO_LARGE",
            "Value exceeds the maximum allowed.",
        ),
        "string_too_short": (
            "STRING_TOO_SHORT",
            "Value is shorter than the minimum length.",
        ),
        "string_too_long": (
            "STRING_TOO_LONG",
            "Value exceeds the maximum length.",
        ),
        "string_pattern_mismatch": (
            "INVALID_FORMAT",
            "Value does not match the required format.",
        ),
        "string_type": ("INVALID_STRING", "Value must be a string."),
        "int_type": ("INVALID_INTEGER", "Value must be a valid integer."),
        "int_parsing": ("INVALID_INTEGER", "Value must be a valid integer."),
        "int_from_float": ("INVALID_INTEGER", "Value must be a valid integer."),
        "bool_type": ("INVALID_BOOLEAN", "Value must be a boolean."),
        "bool_parsing": ("INVALID_BOOLEAN", "Value must be a boolean."),
        "decimal_parsing": ("INVALID_DECIMAL", "Value must be a valid decimal."),
        "decimal_type": ("INVALID_DECIMAL", "Value must be a valid decimal."),
        "decimal_max_digits": ("INVALID_DECIMAL", "Value must be a valid decimal."),
        "decimal_max_places": ("INVALID_DECIMAL", "Value must be a valid decimal."),
        "decimal_whole_digits": ("INVALID_DECIMAL", "Value must be a valid decimal."),
        "finite_number": ("INVALID_DECIMAL", "Value must be a finite number."),
        "uuid_parsing": ("INVALID_UUID", "Value must be a valid UUID."),
        "uuid_type": ("INVALID_UUID", "Value must be a valid UUID."),
        "uuid_version": ("INVALID_UUID", "Value must be a valid UUID."),
        "datetime_parsing": (
            "INVALID_DATETIME",
            "Value must be a valid ISO 8601 timestamp.",
        ),
        "datetime_from_date_parsing": (
            "INVALID_DATETIME",
            "Value must be a valid ISO 8601 timestamp.",
        ),
        "datetime_type": (
            "INVALID_DATETIME",
            "Value must be a valid ISO 8601 timestamp.",
        ),
        "timezone_aware": (
            "TIMEZONE_REQUIRED",
            "Timestamp must include a timezone.",
        ),
        "date_parsing": ("INVALID_DATE", "Value must be a valid ISO 8601 date."),
        "date_from_datetime_parsing": (
            "INVALID_DATE",
            "Value must be a valid ISO 8601 date.",
        ),
        "date_from_datetime_inexact": (
            "INVALID_DATE",
            "Value must be a valid ISO 8601 date.",
        ),
        "date_type": ("INVALID_DATE", "Value must be a valid ISO 8601 date."),
        "literal_error": (
            "INVALID_CHOICE",
            "Value is not one of the supported choices.",
        ),
        "enum": ("INVALID_CHOICE", "Value is not one of the supported choices."),
    }
)
_LOCATION_SCOPES = frozenset({"body", "query", "path", "header", "cookie"})


def _extract_field(loc: object, err_type: str) -> str:
    """Convert a Pydantic error location tuple into a stable field path."""
    if err_type == "json_invalid":
        return "body"
    if not isinstance(loc, tuple | list) or not loc:
        return "request"
    parts = [str(part) for part in loc]
    if parts[0] in _LOCATION_SCOPES:
        remaining = parts[1:]
        return ".".join(remaining) if remaining else parts[0]
    return ".".join(parts)


def _translate_validation_error(
    err: Mapping[str, object],
    *,
    field_prefix: str = "",
) -> ErrorDetail:
    """Map one Pydantic validation error to a safe ErrorDetail without echoing input."""
    err_type = str(err.get("type", ""))
    field = _extract_field(err.get("loc"), err_type)
    if field_prefix:
        field = f"{field_prefix}.{field}" if field != "request" else field_prefix
    if err_type == "greater_than":
        ctx = err.get("ctx")
        if isinstance(ctx, Mapping) and ctx.get("gt") == 0:
            code, message = "MUST_BE_POSITIVE", "Value must be greater than zero."
        else:
            code, message = "VALUE_TOO_SMALL", "Value is below the minimum allowed."
    else:
        code, message = _VALIDATION_ERROR_MAP.get(
            err_type, ("INVALID_VALUE", "Value is invalid.")
        )
    return ErrorDetail(field=field, code=code, message=message)


def translate_validation_errors(
    exc: ValidationError,
    *,
    field_prefix: str = "",
) -> list[ErrorDetail]:
    """Translate a Pydantic ValidationError into sanitized ErrorDetail entries."""
    return [
        _translate_validation_error(err, field_prefix=field_prefix)
        for err in exc.errors()
    ]


async def _handle_validation_error(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    """Translate FastAPI request validation errors into sanitized VALIDATION_ERROR JSON."""
    assert isinstance(exc, RequestValidationError)
    definition = ERROR_CATALOGUE[ErrorCode.VALIDATION_ERROR]
    details = [_translate_validation_error(err) for err in exc.errors()]
    return _build_error_response(
        request=request,
        status_code=definition.http_status,
        error_code=definition.code,
        error_message=definition.error_message,
        retryable=definition.retryable,
        details=details,
    )


async def _handle_unexpected_error(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    """Log unexpected exceptions and return a sanitized 500 INTERNAL_ERROR response."""
    definition = ERROR_CATALOGUE[ErrorCode.INTERNAL_ERROR]
    logger.error(
        "unexpected_error",
        error_code=definition.code,
        exc_info=exc,
    )
    return _build_error_response(
        request=request,
        status_code=definition.http_status,
        error_code=definition.code,
        error_message=definition.error_message,
        retryable=definition.retryable,
    )


class UnhandledErrorMiddleware:
    """Convert unexpected exceptions into a safe INTERNAL_ERROR JSON response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except Exception as exc:
            if response_started:
                raise
            request = Request(scope, receive)
            response = await _handle_unexpected_error(request, exc)
            await response(scope, receive, send)


def install_error_handlers(app: FastAPI) -> None:
    """Install request ID middleware and exception handlers on app and sub-apps."""
    # Add UnhandledErrorMiddleware inside RequestIDMiddleware (Starlette applies LIFO).
    if not any(m.cls is UnhandledErrorMiddleware for m in app.user_middleware):
        app.add_middleware(UnhandledErrorMiddleware)
    if not any(m.cls is RequestIDMiddleware for m in app.user_middleware):
        app.add_middleware(RequestIDMiddleware)
    app.add_exception_handler(ApiError, _handle_api_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(Exception, _handle_unexpected_error)
    app.middleware_stack = None

    for route in app.routes:
        if isinstance(route, Mount) and isinstance(route.app, FastAPI):
            install_error_handlers(route.app)


__all__ = [
    "ERROR_CATALOGUE",
    "REQUEST_ID_HEADER",
    "ApiError",
    "ErrorCode",
    "ErrorDefinition",
    "ErrorDetail",
    "ErrorResponse",
    "RequestIDMiddleware",
    "get_request_id",
    "install_error_handlers",
    "translate_validation_errors",
]
