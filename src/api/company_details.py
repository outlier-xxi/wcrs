"""Business API schemas, routes, and snapshot resolution for Company details."""

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Query, Request, status
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
)
from pydantic_core import PydanticCustomError
from sqlalchemy.ext.asyncio import AsyncConnection

from src.api.companies import UtcDatetime, db_connection, ensure_utc
from src.api.errors import ApiError, ErrorCode
from src.api.money import (
    CurrencyCode,
    EurAmount,
    EurOutputAmount,
    require_eur,
)
from src.api.schemas import ErrorDetail, StrictRequestModel
from src.common.settings import Settings
from src.db.models import Company, CompanyDetails

_INTERNAL_SOURCE = "internal"
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200
_SNAPSHOT_COLUMNS = (
    CompanyDetails.id,
    CompanyDetails.uuid,
    CompanyDetails.company_id,
    CompanyDetails.effective_at,
    CompanyDetails.created_at,
    CompanyDetails.employees,
    CompanyDetails.annual_revenue,
    CompanyDetails.annual_ebitda,
    CompanyDetails.currency,
    CompanyDetails.source,
)


def _reject_non_datetime_input(value: object) -> object:
    """Reject numeric and boolean inputs so only ISO 8601 timestamps are accepted."""
    if isinstance(value, bool | int | float):
        raise PydanticCustomError(
            "datetime_type",
            "Value must be a valid ISO 8601 timestamp.",
        )
    return value


UtcAwareDatetime = Annotated[
    AwareDatetime,
    BeforeValidator(_reject_non_datetime_input),
    AfterValidator(ensure_utc),
]


class CompanyDetailsCreateRequest(StrictRequestModel):
    """Payload to append a new financial snapshot for an existing Company."""

    effective_at: UtcAwareDatetime
    employees: int = Field(strict=True, gt=0)
    annual_revenue: EurAmount
    annual_ebitda: EurAmount | None = None
    currency: CurrencyCode


class CompanyDetailsResponse(BaseModel):
    """Public representation of one Company details financial snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    snapshot_id: UUID
    company_id: UUID
    effective_at: UtcDatetime
    created_at: UtcDatetime
    employees: int
    annual_revenue: EurOutputAmount
    annual_ebitda: EurOutputAmount | None
    currency: str
    source: str


class CompanyDetailsListResponse(BaseModel):
    """Cursor-paginated list of Company details ordered newest effective_at first."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[CompanyDetailsResponse]
    next_cursor: str | None


@dataclass(frozen=True)
class _DetailsCursor:
    """Decoded keyset cursor for (effective_at DESC, id DESC) ordering."""

    effective_at: datetime
    id: int


def _invalid_cursor_error() -> ApiError:
    """Build a safe VALIDATION_ERROR without echoing malformed cursor input."""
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


def _encode_cursor(effective_at: datetime, snapshot_id: int) -> str:
    """Encode (effective_at, id) into an opaque URL-safe cursor token."""
    payload = json.dumps(
        {
            "effective_at": ensure_utc(effective_at).isoformat(),
            "id": snapshot_id,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def _decode_cursor(token: str) -> _DetailsCursor:
    """Decode and validate an opaque Company details pagination cursor."""
    if not token:
        raise _invalid_cursor_error()
    try:
        raw_bytes = base64.urlsafe_b64decode(token.encode("ascii"))
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeEncodeError, UnicodeDecodeError, ValueError, binascii.Error) as exc:
        raise _invalid_cursor_error() from exc

    if not isinstance(data, dict) or set(data.keys()) != {"effective_at", "id"}:
        raise _invalid_cursor_error()

    raw_id = data["id"]
    raw_effective_at = data["effective_at"]
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
        raise _invalid_cursor_error()
    if not isinstance(raw_effective_at, str):
        raise _invalid_cursor_error()

    try:
        parsed_dt = datetime.fromisoformat(raw_effective_at)
    except ValueError as exc:
        raise _invalid_cursor_error() from exc

    if parsed_dt.tzinfo is None:
        raise _invalid_cursor_error()

    return _DetailsCursor(effective_at=ensure_utc(parsed_dt), id=raw_id)


@dataclass(frozen=True)
class ResolvedCompanyDetails:
    """Resolved financial snapshot ready for scoring submission persistence and model input."""

    id: int
    uuid: UUID
    company_id: int
    effective_at: datetime
    created_at: datetime
    employees: int
    annual_revenue: Decimal
    annual_ebitda: Decimal | None
    currency: str
    source: str


async def resolve_company_details(
    connection: AsyncConnection,
    company_internal_id: int,
    as_of: datetime,
    company_details_id: UUID | None = None,
) -> ResolvedCompanyDetails:
    """Resolve an eligible EUR snapshot for a Company as of a receipt timestamp."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware.")
    as_of_utc = ensure_utc(as_of)

    if company_details_id is None:
        stmt = (
            sa.select(*_SNAPSHOT_COLUMNS)
            .where(
                CompanyDetails.company_id == company_internal_id,
                CompanyDetails.effective_at <= as_of_utc,
            )
            .order_by(CompanyDetails.effective_at.desc(), CompanyDetails.id.desc())
            .limit(1)
        )
        row = (await connection.execute(stmt)).mappings().one_or_none()
        if row is None:
            raise ApiError(ErrorCode.COMPANY_DETAILS_MISSING)
    else:
        stmt = sa.select(*_SNAPSHOT_COLUMNS).where(
            CompanyDetails.uuid == company_details_id,
            CompanyDetails.company_id == company_internal_id,
        )
        row = (await connection.execute(stmt)).mappings().one_or_none()
        if row is None:
            raise ApiError(ErrorCode.COMPANY_DETAILS_NOT_FOUND)
        if ensure_utc(row["effective_at"]) > as_of_utc:
            raise ApiError(ErrorCode.COMPANY_DETAILS_NOT_EFFECTIVE)

    require_eur(row["currency"])

    return ResolvedCompanyDetails(
        id=row["id"],
        uuid=row["uuid"],
        company_id=row["company_id"],
        effective_at=ensure_utc(row["effective_at"]),
        created_at=ensure_utc(row["created_at"]),
        employees=row["employees"],
        annual_revenue=row["annual_revenue"],
        annual_ebitda=row["annual_ebitda"],
        currency=row["currency"],
        source=row["source"],
    )


def _to_response(company_id: UUID, row: sa.RowMapping) -> CompanyDetailsResponse:
    """Map a CompanyDetails database row mapping to CompanyDetailsResponse."""
    return CompanyDetailsResponse(
        snapshot_id=row["uuid"],
        company_id=company_id,
        effective_at=row["effective_at"],
        created_at=row["created_at"],
        employees=row["employees"],
        annual_revenue=row["annual_revenue"],
        annual_ebitda=row["annual_ebitda"],
        currency=row["currency"],
        source=row["source"],
    )


def create_company_details_router() -> APIRouter:
    """Create Business API routes for Company details snapshots."""
    router = APIRouter()

    @router.post(
        "/companies/{company_id}/details",
        status_code=status.HTTP_201_CREATED,
        response_model=CompanyDetailsResponse,
    )
    async def create_company_details(
        company_id: UUID,
        payload: CompanyDetailsCreateRequest,
        request: Request,
    ) -> CompanyDetailsResponse:
        """Append an internal financial snapshot for a registered Company."""
        require_eur(payload.currency)

        engine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        async with db_connection(engine, settings, transactional=True) as conn:
            internal_company_id = await conn.scalar(
                sa.select(Company.id).where(Company.uuid == company_id)
            )
            if internal_company_id is None:
                raise ApiError(ErrorCode.COMPANY_NOT_FOUND)

            insert_stmt = (
                sa.insert(CompanyDetails)
                .values(
                    company_id=internal_company_id,
                    effective_at=payload.effective_at,
                    employees=payload.employees,
                    annual_revenue=payload.annual_revenue,
                    annual_ebitda=payload.annual_ebitda,
                    currency=payload.currency,
                    source=_INTERNAL_SOURCE,
                )
                .returning(
                    CompanyDetails.uuid,
                    CompanyDetails.effective_at,
                    CompanyDetails.created_at,
                    CompanyDetails.employees,
                    CompanyDetails.annual_revenue,
                    CompanyDetails.annual_ebitda,
                    CompanyDetails.currency,
                    CompanyDetails.source,
                )
            )
            created = (await conn.execute(insert_stmt)).mappings().one()

        return _to_response(company_id, created)

    @router.get(
        "/companies/{company_id}/details",
        response_model=CompanyDetailsListResponse,
    )
    async def list_company_details(
        company_id: UUID,
        request: Request,
        limit: Annotated[int, Query(ge=1, le=_MAX_LIMIT)] = _DEFAULT_LIMIT,
        cursor: Annotated[str | None, Query()] = None,
        effective_from: Annotated[UtcAwareDatetime | None, Query()] = None,
        effective_to: Annotated[UtcAwareDatetime | None, Query()] = None,
    ) -> CompanyDetailsListResponse:
        """List Company details ordered by effective_at DESC, id DESC with cursor pagination."""
        if (
            effective_from is not None
            and effective_to is not None
            and effective_from > effective_to
        ):
            raise ApiError(
                ErrorCode.VALIDATION_ERROR,
                details=[
                    ErrorDetail(
                        field="effective_from",
                        code="INVALID_RANGE",
                        message="effective_from must be less than or equal to effective_to.",
                    )
                ],
            )

        decoded_cursor = _decode_cursor(cursor) if cursor is not None else None

        engine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        async with db_connection(engine, settings) as conn:
            internal_company_id = await conn.scalar(
                sa.select(Company.id).where(Company.uuid == company_id)
            )
            if internal_company_id is None:
                raise ApiError(ErrorCode.COMPANY_NOT_FOUND)

            stmt = sa.select(*_SNAPSHOT_COLUMNS).where(
                CompanyDetails.company_id == internal_company_id
            )

            if effective_from is not None:
                stmt = stmt.where(CompanyDetails.effective_at >= effective_from)
            if effective_to is not None:
                stmt = stmt.where(CompanyDetails.effective_at <= effective_to)
            if decoded_cursor is not None:
                stmt = stmt.where(
                    sa.or_(
                        CompanyDetails.effective_at < decoded_cursor.effective_at,
                        sa.and_(
                            CompanyDetails.effective_at == decoded_cursor.effective_at,
                            CompanyDetails.id < decoded_cursor.id,
                        ),
                    )
                )

            stmt = stmt.order_by(
                CompanyDetails.effective_at.desc(),
                CompanyDetails.id.desc(),
            ).limit(limit + 1)

            rows = (await conn.execute(stmt)).mappings().all()

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_cursor = (
            _encode_cursor(page_rows[-1]["effective_at"], page_rows[-1]["id"])
            if has_more
            else None
        )
        return CompanyDetailsListResponse(
            items=[_to_response(company_id, row) for row in page_rows],
            next_cursor=next_cursor,
        )

    return router
