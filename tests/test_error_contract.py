"""Tests for the error catalogue, request IDs, and standardized error responses."""

from decimal import Decimal
from uuid import UUID, uuid4, uuid7

import httpx
import pytest
from fastapi import FastAPI, Query
from pydantic import Field, ValidationError, field_validator
from sqlalchemy.exc import OperationalError

from src.api.app import create_app
from src.api.errors import (
    ERROR_CATALOGUE,
    ApiError,
    ErrorCode,
    ErrorDetail,
    ErrorResponse,
    install_error_handlers,
)
from src.api.schemas import StrictRequestModel
from src.common.settings import Settings


def _test_settings(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> Settings:
    """Build isolated settings without reading the local .env file."""
    monkeypatch.setenv("DB_PASSWORD", "super-secret-password")
    return Settings(_env_file=None, **overrides)


@pytest.mark.parametrize(
    ("code", "http_status", "retryable", "message"),
    [
        ("VALIDATION_ERROR", 422, False, "Request validation failed."),
        ("COMPANY_NOT_FOUND", 404, False, "Company does not exist."),
        (
            "COMPANY_DETAILS_MISSING",
            409,
            False,
            "No financial snapshot is effective for this company.",
        ),
        ("UNSUPPORTED_CURRENCY", 422, False, "Only EUR is supported."),
        (
            "IDEMPOTENCY_CONFLICT",
            409,
            False,
            "This idempotency key was already used with different request data.",
        ),
        ("MODEL_UNAVAILABLE", 503, True, "No model is currently deployed."),
        (
            "MODEL_INPUT_INVALID",
            422,
            False,
            "The financial data does not meet the model's input requirements.",
        ),
        (
            "MODEL_EXECUTION_FAILED",
            500,
            False,
            "The model could not complete the assessment.",
        ),
        (
            "MODEL_TIMEOUT",
            503,
            True,
            "Scoring exceeded the execution time limit.",
        ),
        (
            "MODEL_OUTPUT_INVALID",
            500,
            False,
            "The model returned an invalid prediction.",
        ),
        (
            "DATABASE_UNAVAILABLE",
            503,
            True,
            "The database is temporarily unavailable.",
        ),
        (
            "COMPANY_ALREADY_EXISTS",
            409,
            False,
            "A company with this tax ID already exists.",
        ),
        (
            "COMPANY_DETAILS_NOT_FOUND",
            404,
            False,
            "Financial snapshot does not exist for this company.",
        ),
        (
            "COMPANY_DETAILS_NOT_EFFECTIVE",
            422,
            False,
            "Financial snapshot is not yet effective.",
        ),
        ("INVALID_REGION", 422, False, "Region code is unknown."),
        ("INVALID_SECTOR", 422, False, "Sector code is unknown."),
        ("SUBMISSION_NOT_FOUND", 404, False, "Scoring submission does not exist."),
        ("RESULT_NOT_FOUND", 404, False, "Scoring result does not exist."),
        ("MODEL_NOT_FOUND", 404, False, "Model does not exist."),
        ("MODEL_VERSION_NOT_FOUND", 404, False, "Model version does not exist."),
        (
            "MODEL_DEPLOYMENT_NOT_FOUND",
            404,
            False,
            "Model deployment does not exist.",
        ),
        (
            "UNSUPPORTED_MODEL_IMPLEMENTATION",
            422,
            False,
            "Model implementation is unsupported.",
        ),
        (
            "INVALID_MODEL_PARAMETERS",
            422,
            False,
            "Model parameters are invalid.",
        ),
        ("INTERNAL_ERROR", 500, False, "An unexpected error occurred."),
        (
            "MODEL_ALREADY_EXISTS",
            409,
            False,
            "A model with this name already exists.",
        ),
        (
            "ACTIVE_DEPLOYMENT_CHANGED",
            409,
            False,
            "The active deployment changed. Review it before deploying again.",
        ),
        (
            "APPLICATION_COMPANY_CONFLICT",
            409,
            False,
            "This application already belongs to a different company.",
        ),
        (
            "INCOMPATIBLE_MODEL_IMPLEMENTATION",
            422,
            False,
            "This service cannot run the selected model version.",
        ),
        (
            "MODEL_INTEGRITY_CHECK_FAILED",
            422,
            False,
            "The stored model failed its integrity check.",
        ),
        (
            "MODEL_SMOKE_TEST_FAILED",
            422,
            False,
            "The candidate failed its test prediction.",
        ),
        (
            "MODEL_LOADING_FAILED",
            503,
            True,
            "The selected model could not be loaded.",
        ),
    ],
)
def test_error_catalogue_matches_spec(
    code: str,
    http_status: int,
    retryable: bool,
    message: str,
) -> None:
    """Every specified error code maps to the spec HTTP status, retry flag, and message."""
    error_code = ErrorCode(code)
    definition = ERROR_CATALOGUE[error_code]
    assert definition.code == error_code
    assert definition.http_status == http_status
    assert definition.retryable is retryable
    assert definition.error_message == message


def test_error_catalogue_has_exact_spec_coverage() -> None:
    """Catalogue contains every ErrorCode with no missing or extra entries."""
    assert set(ERROR_CATALOGUE) == set(ErrorCode)
    assert len(ERROR_CATALOGUE) == 31


def test_api_error_and_error_response_defaults() -> None:
    """ApiError inherits catalogue status, retryable flag, message, and empty details."""
    err = ApiError(ErrorCode.MODEL_TIMEOUT)
    assert err.code is ErrorCode.MODEL_TIMEOUT
    assert err.http_status == 503
    assert err.retryable is True
    assert err.error_message == "Scoring exceeded the execution time limit."
    assert err.details == ()

    request_id = uuid7()
    payload = ErrorResponse(
        error_code=err.code,
        error_message=err.error_message,
        request_id=request_id,
        retryable=err.retryable,
        details=list(err.details),
    )
    dumped = payload.model_dump(mode="json")
    assert dumped == {
        "error_code": "MODEL_TIMEOUT",
        "error_message": "Scoring exceeded the execution time limit.",
        "request_id": str(request_id),
        "retryable": True,
        "details": [],
    }
    assert UUID(dumped["request_id"]).version == 7


def test_strict_request_model_rejects_unknown_fields() -> None:
    """StrictRequestModel rejects extra fields via extra='forbid'."""

    class SampleRequest(StrictRequestModel):
        name: str

    parsed = SampleRequest(name="ok")
    assert parsed.name == "ok"

    with pytest.raises(ValidationError) as exc_info:
        SampleRequest(name="ok", unexpected="secret")
    assert exc_info.value.errors()[0]["type"] == "extra_forbidden"
    assert (
        ErrorDetail(
            field="unexpected",
            code="UNKNOWN_FIELD",
            message="Unknown field is not permitted.",
        ).field
        == "unexpected"
    )


@pytest.mark.anyio
async def test_request_id_header_generated_per_request_on_success_and_readiness_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return a fresh UUIDv7 X-Request-ID on success and 503, ignoring caller headers."""
    app = create_app(_test_settings(monkeypatch, db_port=1, db_pool_timeout=0.05))
    caller_id = str(uuid4())

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        first = await client.get("/health/live", headers={"X-Request-ID": caller_id})
        second = await client.get("/health/live", headers={"X-Request-ID": caller_id})
        not_ready = await client.get("/health/ready", headers={"X-Request-ID": "spoof"})

    for response in (first, second, not_ready):
        header_id = response.headers.get("X-Request-ID")
        assert header_id is not None
        assert header_id != caller_id
        assert header_id != "spoof"
        parsed = UUID(header_id)
        assert parsed.version == 7

    assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]


@pytest.mark.anyio
async def test_api_error_handler_returns_catalogue_payload_and_matching_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ApiError produces the catalogue HTTP status, JSON body, and matching X-Request-ID."""
    app = create_app(_test_settings(monkeypatch, db_port=1))

    @app.get("/_test/company-missing")
    async def raise_company_missing() -> None:
        raise ApiError(ErrorCode.COMPANY_NOT_FOUND)

    @app.get("/_test/model-unavailable")
    async def raise_model_unavailable() -> None:
        raise ApiError(ErrorCode.MODEL_UNAVAILABLE)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        not_found = await client.get("/_test/company-missing")
        unavailable = await client.get("/_test/model-unavailable")

    assert not_found.status_code == 404
    assert not_found.json() == {
        "error_code": "COMPANY_NOT_FOUND",
        "error_message": "Company does not exist.",
        "request_id": not_found.headers["X-Request-ID"],
        "retryable": False,
        "details": [],
    }
    assert UUID(not_found.headers["X-Request-ID"]).version == 7

    assert unavailable.status_code == 503
    assert unavailable.json() == {
        "error_code": "MODEL_UNAVAILABLE",
        "error_message": "No model is currently deployed.",
        "request_id": unavailable.headers["X-Request-ID"],
        "retryable": True,
        "details": [],
    }
    assert UUID(unavailable.headers["X-Request-ID"]).version == 7


@pytest.mark.anyio
async def test_http_exception_handler_standardizes_404_and_405(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Routing 404 and 405 errors return the standardized error payload and X-Request-ID."""
    app = create_app(_test_settings(monkeypatch, db_port=1))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        not_found = await client.get("/api/v1/business/nonexistent")
        method_not_allowed = await client.post("/health/live")

    assert not_found.status_code == 404
    nf_body = not_found.json()
    assert nf_body == {
        "error_code": "NOT_FOUND",
        "error_message": "Not Found",
        "request_id": not_found.headers["X-Request-ID"],
        "retryable": False,
        "details": [],
    }
    assert UUID(nf_body["request_id"]).version == 7

    assert method_not_allowed.status_code == 405
    mna_body = method_not_allowed.json()
    assert mna_body == {
        "error_code": "METHOD_NOT_ALLOWED",
        "error_message": "Method Not Allowed",
        "request_id": method_not_allowed.headers["X-Request-ID"],
        "retryable": False,
        "details": [],
    }
    assert UUID(mna_body["request_id"]).version == 7


@pytest.mark.anyio
async def test_validation_error_translates_fields_and_hides_rejected_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RequestValidationError translates body, query, and JSON errors without echoing inputs."""
    app = create_app(_test_settings(monkeypatch, db_port=1))

    class SamplePayload(StrictRequestModel):
        company_id: UUID
        requested_amount: Decimal = Field(gt=0)
        name: str

    @app.post("/_test/validate/{item_id}")
    async def validate_endpoint(
        item_id: int,
        payload: SamplePayload,
        limit: int = Query(default=10, gt=0),
    ) -> dict[str, str]:
        return {"item_id": str(item_id), "limit": str(limit), "name": payload.name}

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        invalid_fields = await client.post(
            "/_test/validate/SECRET_PATH?limit=-999999",
            json={
                "company_id": "SECRET_BAD_UUID",
                "requested_amount": "-42.50",
                "unexpected_extra": "SECRET_EXTRA_VALUE",
            },
        )
        malformed_json = await client.post(
            "/_test/validate/1",
            content=b'{"name": "SECRET_JSON_VALUE"',
            headers={"content-type": "application/json"},
        )
        non_utf8 = await client.post(
            "/_test/validate/1",
            content=b"\xff\xfeSECRET_BYTES",
            headers={"content-type": "application/json"},
        )

    assert invalid_fields.status_code == 422
    body = invalid_fields.json()
    assert body["error_code"] == "VALIDATION_ERROR"
    assert body["error_message"] == "Request validation failed."
    assert body["retryable"] is False
    assert body["request_id"] == invalid_fields.headers["X-Request-ID"]
    assert UUID(body["request_id"]).version == 7

    details_by_field = {item["field"]: item for item in body["details"]}
    assert set(details_by_field) == {
        "item_id",
        "limit",
        "company_id",
        "requested_amount",
        "name",
        "unexpected_extra",
    }
    assert details_by_field["unexpected_extra"]["code"] == "UNKNOWN_FIELD"
    assert details_by_field["name"]["code"] == "FIELD_REQUIRED"
    assert details_by_field["requested_amount"]["code"] == "MUST_BE_POSITIVE"
    assert details_by_field["company_id"]["code"] == "INVALID_UUID"
    assert details_by_field["item_id"]["code"] == "INVALID_INTEGER"
    assert details_by_field["limit"]["code"] == "MUST_BE_POSITIVE"

    for secret in (
        "SECRET_PATH",
        "-999999",
        "SECRET_BAD_UUID",
        "-42.50",
        "SECRET_EXTRA_VALUE",
    ):
        assert secret not in invalid_fields.text

    for bad_req, expected_secret in (
        (malformed_json, "SECRET_JSON_VALUE"),
        (non_utf8, "SECRET_BYTES"),
    ):
        assert bad_req.status_code == 422
        bad_body = bad_req.json()
        assert bad_body == {
            "error_code": "VALIDATION_ERROR",
            "error_message": "Request validation failed.",
            "request_id": bad_req.headers["X-Request-ID"],
            "retryable": False,
            "details": [
                {
                    "field": "body",
                    "code": "INVALID_JSON",
                    "message": "Request body must be valid JSON.",
                }
            ],
        }
        assert expected_secret not in bad_req.text


@pytest.mark.anyio
async def test_unexpected_exception_and_db_error_return_safe_internal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected RuntimeError and DB errors return 500 INTERNAL_ERROR without leaks."""
    app = create_app(_test_settings(monkeypatch, db_port=1))

    @app.get("/_test/crash")
    async def crash() -> None:
        raise RuntimeError("SECRET_STACK_TRACE_DETAIL")

    @app.get("/_test/db-crash")
    async def db_crash() -> None:
        raise OperationalError(
            "SELECT * FROM companies WHERE tax_id = 'SECRET_TAX_ID'",
            {"password": "super-secret-password"},
            Exception("FATAL: password authentication failed for user wcrs_app"),
        )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        crash_resp = await client.get("/_test/crash")
        db_resp = await client.get("/_test/db-crash")

    for resp in (crash_resp, db_resp):
        assert resp.status_code == 500
        assert resp.json() == {
            "error_code": "INTERNAL_ERROR",
            "error_message": "An unexpected error occurred.",
            "request_id": resp.headers["X-Request-ID"],
            "retryable": False,
            "details": [],
        }
        assert UUID(resp.headers["X-Request-ID"]).version == 7

    for leaked in (
        "SECRET_STACK_TRACE_DETAIL",
        "RuntimeError",
        "Traceback",
        "SELECT * FROM companies",
        "SECRET_TAX_ID",
        "super-secret-password",
        "OperationalError",
        "wcrs_app",
    ):
        assert leaked not in crash_resp.text
        assert leaked not in db_resp.text


@pytest.mark.anyio
async def test_mounted_subapp_shares_request_id_and_standardized_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mounted FastAPI sub-apps enforce the same X-Request-ID and error contract."""
    app = create_app(_test_settings(monkeypatch, db_port=1))
    sub_app = FastAPI()

    class SubPayload(StrictRequestModel):
        count: int = Field(gt=0)

    @sub_app.get("/ok")
    async def sub_ok() -> dict[str, str]:
        return {"status": "sub_ok"}

    @sub_app.post("/validate")
    async def sub_validate(payload: SubPayload) -> dict[str, int]:
        return {"count": payload.count}

    @sub_app.get("/api-error")
    async def sub_api_error() -> None:
        raise ApiError(ErrorCode.SUBMISSION_NOT_FOUND)

    @sub_app.get("/crash")
    async def sub_crash() -> None:
        raise ValueError("SECRET_SUBAPP_EXCEPTION")

    app.mount("/sub", sub_app)
    install_error_handlers(app)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        ok_resp = await client.get("/sub/ok", headers={"X-Request-ID": "caller-id"})
        val_resp = await client.post("/sub/validate", json={"count": 0, "extra": 1})
        not_found_resp = await client.get("/sub/missing")
        api_err_resp = await client.get("/sub/api-error")
        crash_resp = await client.get("/sub/crash")

    assert ok_resp.status_code == 200
    assert ok_resp.headers["X-Request-ID"] != "caller-id"
    assert UUID(ok_resp.headers["X-Request-ID"]).version == 7

    assert val_resp.status_code == 422
    val_body = val_resp.json()
    assert val_body["error_code"] == "VALIDATION_ERROR"
    assert val_body["request_id"] == val_resp.headers["X-Request-ID"]
    assert {d["field"] for d in val_body["details"]} == {"count", "extra"}

    assert not_found_resp.status_code == 404
    assert not_found_resp.json() == {
        "error_code": "NOT_FOUND",
        "error_message": "Not Found",
        "request_id": not_found_resp.headers["X-Request-ID"],
        "retryable": False,
        "details": [],
    }

    assert api_err_resp.status_code == 404
    assert api_err_resp.json() == {
        "error_code": "SUBMISSION_NOT_FOUND",
        "error_message": "Scoring submission does not exist.",
        "request_id": api_err_resp.headers["X-Request-ID"],
        "retryable": False,
        "details": [],
    }

    assert crash_resp.status_code == 500
    assert crash_resp.json() == {
        "error_code": "INTERNAL_ERROR",
        "error_message": "An unexpected error occurred.",
        "request_id": crash_resp.headers["X-Request-ID"],
        "retryable": False,
        "details": [],
    }
    assert "SECRET_SUBAPP_EXCEPTION" not in crash_resp.text


@pytest.mark.anyio
async def test_nested_validation_paths_value_error_sanitization_and_api_error_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nested fields format as dotted paths, value_error hides messages, and ApiError preserves details."""
    app = create_app(_test_settings(monkeypatch, db_port=1))

    class NestedParams(StrictRequestModel):
        floor: Decimal = Field(gt=0)

        @field_validator("floor")
        @classmethod
        def check_floor(cls, value: Decimal) -> Decimal:
            if value > 1000:
                raise ValueError(f"SECRET_VALIDATOR_DETAIL:{value}")
            return value

    class OuterPayload(StrictRequestModel):
        params: NestedParams

    @app.post("/_test/nested")
    async def nested_endpoint(payload: OuterPayload) -> dict[str, str]:
        return {"floor": str(payload.params.floor)}

    @app.get("/_test/explicit-details")
    async def explicit_details() -> None:
        raise ApiError(
            ErrorCode.MODEL_EXECUTION_FAILED,
            retryable=True,
            details=[
                ErrorDetail(
                    field="requested_amount",
                    code="MUST_BE_POSITIVE",
                    message="Requested amount must be greater than zero.",
                )
            ],
        )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        nested_resp = await client.post(
            "/_test/nested",
            json={"params": {"floor": "2500"}},
            headers={"X-Request-ID": "caller-supplied"},
        )
        explicit_resp = await client.get("/_test/explicit-details")

    assert nested_resp.status_code == 422
    nested_body = nested_resp.json()
    assert nested_resp.headers["X-Request-ID"] != "caller-supplied"
    assert nested_body == {
        "error_code": "VALIDATION_ERROR",
        "error_message": "Request validation failed.",
        "request_id": nested_resp.headers["X-Request-ID"],
        "retryable": False,
        "details": [
            {
                "field": "params.floor",
                "code": "INVALID_VALUE",
                "message": "Value is invalid.",
            }
        ],
    }
    assert "SECRET_VALIDATOR_DETAIL" not in nested_resp.text
    assert "2500" not in nested_resp.text

    assert explicit_resp.status_code == 500
    assert explicit_resp.json() == {
        "error_code": "MODEL_EXECUTION_FAILED",
        "error_message": "The model could not complete the assessment.",
        "request_id": explicit_resp.headers["X-Request-ID"],
        "retryable": True,
        "details": [
            {
                "field": "requested_amount",
                "code": "MUST_BE_POSITIVE",
                "message": "Requested amount must be greater than zero.",
            }
        ],
    }
