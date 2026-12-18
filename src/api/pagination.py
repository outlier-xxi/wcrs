"""Shared cursor pagination schemas, opaque tokens, and query helpers."""

import base64
import binascii
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict

from src.api.errors import ApiError, ErrorCode
from src.api.schemas import ErrorDetail

DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 200


def _invalid_cursor_error() -> ApiError:
    """Return a sanitized 422 VALIDATION_ERROR for malformed pagination cursors."""
    return ApiError(
        ErrorCode.VALIDATION_ERROR,
        details=[
            ErrorDetail(
                field="cursor",
                code="INVALID_CURSOR",
                message="Cursor is invalid.",
            )
        ],
    )


class PaginationParams:
    """Standard cursor pagination query parameters."""

    def __init__(
        self,
        limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
        cursor: str | None = Query(default=None),
    ) -> None:
        self.limit = limit
        self.cursor = cursor


PaginationQuery = Annotated[PaginationParams, Depends()]


class Page[ItemT](BaseModel):
    """Standard cursor-paginated collection response."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[ItemT]
    next_cursor: str | None = None


def encode_cursor(payload: Mapping[str, Any]) -> str:
    """Encode a cursor payload as an opaque URL-safe base64 JSON string."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(
    token: str,
    *,
    required_keys: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Decode and validate an opaque cursor token."""
    if not token or not token.strip() or token != token.strip():
        raise _invalid_cursor_error()
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, binascii.Error):
        raise _invalid_cursor_error() from None
    if not isinstance(parsed, dict):
        raise _invalid_cursor_error()
    if required_keys is not None and set(parsed) != set(required_keys):
        raise _invalid_cursor_error()
    return parsed


def encode_keyset_cursor(
    timestamp: datetime,
    row_id: int,
    *,
    scope: str | None = None,
) -> str:
    """Encode a deterministic `(timestamp, id)` keyset cursor in UTC."""
    payload: dict[str, Any] = {
        "ts": timestamp.astimezone(UTC).isoformat(),
        "id": row_id,
    }
    if scope is not None:
        payload["scope"] = scope
    return encode_cursor(payload)


def decode_keyset_cursor(
    token: str,
    *,
    expected_scope: str | None = None,
) -> tuple[datetime, int]:
    """Decode and validate a `(timestamp, id)` keyset cursor."""
    required_keys: tuple[str, ...] = (
        ("ts", "id", "scope") if expected_scope is not None else ("ts", "id")
    )
    payload = decode_cursor(token, required_keys=required_keys)
    if expected_scope is not None and payload["scope"] != expected_scope:
        raise _invalid_cursor_error()
    raw_ts = payload["ts"]
    raw_id = payload["id"]
    if (
        not isinstance(raw_ts, str)
        or isinstance(raw_id, bool)
        or not isinstance(raw_id, int)
        or raw_id <= 0
    ):
        raise _invalid_cursor_error()
    try:
        parsed_ts = datetime.fromisoformat(raw_ts)
    except ValueError:
        raise _invalid_cursor_error() from None
    if parsed_ts.tzinfo is None:
        raise _invalid_cursor_error()
    return parsed_ts.astimezone(UTC), raw_id


def validate_date_range(
    range_from: datetime | None,
    range_to: datetime | None,
    *,
    from_field: str = "created_from",
    to_field: str = "created_to",
) -> None:
    """Validate an inclusive UTC date range, raising 422 VALIDATION_ERROR if inverted."""
    if range_from is not None and range_to is not None and range_from > range_to:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            details=[
                ErrorDetail(
                    field=from_field,
                    code="INVALID_RANGE",
                    message=f"{from_field} must be less than or equal to {to_field}.",
                )
            ],
        )


def build_page[RowT, ItemT](
    rows: Sequence[RowT],
    *,
    limit: int,
    item_builder: Callable[[RowT], ItemT],
    cursor_builder: Callable[[RowT], str],
) -> Page[ItemT]:
    """Slice `limit + 1` fetched rows into a `Page` with an optional `next_cursor`."""
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    items = [item_builder(row) for row in page_rows]
    next_cursor = cursor_builder(page_rows[-1]) if has_more and page_rows else None
    return Page(items=items, next_cursor=next_cursor)
