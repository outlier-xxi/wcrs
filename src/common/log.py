"""Structured JSON logging and sensitive-data sanitization."""

import sys
from collections.abc import MutableMapping
from typing import Any
from uuid import UUID

import structlog

_SENSITIVE_KEYS = frozenset(
    {
        "annual_ebitda",
        "annual_revenue",
        "app_password",
        "authorization",
        "body",
        "company_name",
        "cookie",
        "db_password",
        "migrator_password",
        "name",
        "password",
        "payload",
        "postgres_password",
        "request_body",
        "requested_amount",
        "secret",
        "stack",
        "stack_info",
        "tax_id",
        "traceback",
    }
)


def _is_sensitive_key(key: str) -> bool:
    """Return True when a log field name could carry sensitive inputs or secrets."""
    lowered = key.lower()
    return (
        lowered in _SENSITIVE_KEYS
        or "password" in lowered
        or "secret" in lowered
    )


def _extract_exception_type(exc_info: object) -> str | None:
    """Extract only the exception class name without traceback or message."""
    if isinstance(exc_info, BaseException):
        return type(exc_info).__name__
    if isinstance(exc_info, tuple) and exc_info and exc_info[0] is not None:
        exc_type = exc_info[0]
        return exc_type.__name__ if isinstance(exc_type, type) else str(exc_type)
    if exc_info is True:
        current_type = sys.exc_info()[0]
        if current_type is not None:
            return current_type.__name__
    return None


def _sanitize_event_dict(
    _: Any,
    __: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Strip raw exceptions/tracebacks, redact sensitive fields, and normalize UUIDs."""
    exc_info = event_dict.pop("exc_info", None)
    event_dict.pop("exception", None)
    event_dict.pop("stack_info", None)
    event_dict.pop("stack", None)
    event_dict.pop("traceback", None)

    if exc_info:
        exc_type = _extract_exception_type(exc_info)
        if exc_type is not None:
            event_dict.setdefault("exception_type", exc_type)

    for key in list(event_dict.keys()):
        if _is_sensitive_key(str(key)):
            del event_dict[key]
            continue
        value = event_dict[key]
        if isinstance(value, BaseException):
            event_dict[key] = type(value).__name__
        elif isinstance(value, UUID):
            event_dict[key] = str(value)

    return event_dict


def _make_service_metadata_processor(
    service: str,
    environment: str,
    build_version: str,
) -> structlog.types.Processor:
    """Attach service, environment, and build_version to every structured log event."""

    def _add_service_metadata(
        _: Any,
        __: str,
        event_dict: MutableMapping[str, Any],
    ) -> MutableMapping[str, Any]:
        event_dict.setdefault("service", service)
        event_dict.setdefault("environment", environment)
        event_dict.setdefault("build_version", build_version)
        return event_dict

    return _add_service_metadata


def configure_logging(
    *,
    service: str = "wcrs-api",
    environment: str = "local",
    build_version: str = "0.1.0",
) -> None:
    """Configure structlog to emit single-line sanitized JSON records on stdout."""
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _make_service_metadata_processor(service, environment, build_version),
            _sanitize_event_dict,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.BoundLogger,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )


configure_logging()
logger = structlog.get_logger()

__all__ = ["configure_logging", "logger"]
