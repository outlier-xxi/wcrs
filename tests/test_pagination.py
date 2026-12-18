"""Tests for cursor pagination encoding, decoding, and query bounds."""

from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from src.api.errors import ApiError, ErrorCode, install_error_handlers
from src.api.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    Page,
    PaginationQuery,
    decode_cursor,
    encode_cursor,
)


def test_cursor_round_trip_and_page_model() -> None:
    """Encode and decode opaque cursor payloads and construct empty/full pages."""
    payload = {"id": 42, "ts": "2026-06-01T10:15:30.123456+00:00"}
    token = encode_cursor(payload)
    assert isinstance(token, str)
    assert "42" not in token
    assert decode_cursor(token, required_keys=("id", "ts")) == payload

    empty: Page[str] = Page(items=[], next_cursor=None)
    assert empty.model_dump() == {"items": [], "next_cursor": None}


@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "   ",
        "!!!not-base64!!!",
        "YWJj",  # 'abc' (valid base64, not JSON)
        "WzEsMl0=",  # '[1,2]' (valid JSON list, not dict)
        "bnVsbA==",  # 'null'
        encode_cursor({"id": 1}),  # missing required 'ts'
        encode_cursor({"id": 1, "ts": "2026-01-01T00:00:00Z", "extra": 2}),  # extra key
    ],
)
def test_decode_cursor_rejects_malformed_tokens(bad_token: str) -> None:
    """Invalid or mismatched cursor tokens raise 422 VALIDATION_ERROR without echoing input."""
    with pytest.raises(ApiError) as exc_info:
        decode_cursor(bad_token, required_keys=("id", "ts"))

    err = exc_info.value
    assert err.code is ErrorCode.VALIDATION_ERROR
    assert err.http_status == 422
    assert len(err.details) == 1
    assert err.details[0].field == "cursor"
    assert err.details[0].code == "INVALID_CURSOR"
    if bad_token.strip():
        assert bad_token not in err.details[0].message


@pytest.mark.anyio
async def test_pagination_params_defaults_and_bounds() -> None:
    """PaginationParams defaults limit to 50 and enforces 1 <= limit <= 200."""
    assert DEFAULT_PAGE_LIMIT == 50
    assert MAX_PAGE_LIMIT == 200

    app = FastAPI()
    install_error_handlers(app)

    @app.get("/items")
    async def list_items(
        pagination: PaginationQuery,
    ) -> dict[str, object]:
        return {"limit": pagination.limit, "cursor": pagination.cursor}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        default_resp = await client.get("/items")
        max_resp = await client.get("/items?limit=200")
        too_small = await client.get("/items?limit=0")
        too_large = await client.get("/items?limit=201")
        bad_cursor = await client.get("/items?cursor=SECRET_BAD_CURSOR")
        assert bad_cursor.status_code == 200  # raw dependency does not decode

    assert default_resp.status_code == 200
    assert default_resp.json() == {"limit": 50, "cursor": None}

    assert max_resp.status_code == 200
    assert max_resp.json() == {"limit": 200, "cursor": None}

    for err_resp, expected_code in (
        (too_small, "VALUE_TOO_SMALL"),
        (too_large, "VALUE_TOO_LARGE"),
    ):
        assert err_resp.status_code == 422
        body = err_resp.json()
        assert body["error_code"] == "VALIDATION_ERROR"
        assert UUID(body["request_id"]).version == 7
        assert body["details"][0]["field"] == "limit"
        assert body["details"][0]["code"] == expected_code


def test_decode_cursor_timestamp_id_helper_round_trip() -> None:
    """Timestamp-plus-ID keyset cursor preserves microsecond UTC timestamps and integer IDs."""
    from src.api.pagination import decode_keyset_cursor, encode_keyset_cursor

    ts = datetime(2026, 6, 1, 10, 15, 30, 123456, tzinfo=UTC)
    token = encode_keyset_cursor(ts, 99)
    decoded_ts, decoded_id = decode_keyset_cursor(token)
    assert decoded_ts == ts
    assert decoded_id == 99

    with pytest.raises(ApiError) as exc_info:
        decode_keyset_cursor(encode_cursor({"ts": "not-a-date", "id": 1}))
    assert exc_info.value.code is ErrorCode.VALIDATION_ERROR
    assert exc_info.value.details[0].field == "cursor"
    assert exc_info.value.details[0].code == "INVALID_CURSOR"

    with pytest.raises(ApiError) as exc_info2:
        decode_keyset_cursor(encode_cursor({"ts": "2026-06-01T10:00:00", "id": 1}))
    assert exc_info2.value.code is ErrorCode.VALIDATION_ERROR
    assert exc_info2.value.details[0].code == "INVALID_CURSOR"

    with pytest.raises(ApiError) as exc_info3:
        decode_keyset_cursor(encode_cursor({"ts": ts.isoformat(), "id": True}))
    assert exc_info3.value.code is ErrorCode.VALIDATION_ERROR
    assert exc_info3.value.details[0].code == "INVALID_CURSOR"
