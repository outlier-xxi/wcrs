"""Business API schemas, routes, and snapshot resolution for Company details."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncConnection

from src.api.db import db_connection
from src.api.errors import ApiError, ErrorCode
from src.api.money import (
    CurrencyCode,
    EurAmount,
    EurOutputAmount,
    require_eur,
)
from src.api.pagination import (
    Page,
    PaginationQuery,
    build_page,
    decode_keyset_cursor,
    encode_keyset_cursor,
    validate_date_range,
)
from src.api.schemas import (
    StrictRequestModel,
    UtcAwareDatetime,
    UtcDatetime,
    ensure_utc,
)
from src.common.settings import Settings
from src.db.models import Company, CompanyDetails

_INTERNAL_SOURCE = "internal"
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
        response_model=Page[CompanyDetailsResponse],
    )
    async def list_company_details(
        company_id: UUID,
        request: Request,
        pagination: PaginationQuery,
        effective_from: Annotated[UtcAwareDatetime | None, Query()] = None,
        effective_to: Annotated[UtcAwareDatetime | None, Query()] = None,
    ) -> Page[CompanyDetailsResponse]:
        """List Company details ordered by effective_at DESC, id DESC with cursor pagination."""
        validate_date_range(
            effective_from,
            effective_to,
            from_field="effective_from",
            to_field="effective_to",
        )
        cursor_pos = (
            decode_keyset_cursor(pagination.cursor)
            if pagination.cursor is not None
            else None
        )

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
            if cursor_pos is not None:
                cursor_ts, cursor_id = cursor_pos
                stmt = stmt.where(
                    sa.tuple_(CompanyDetails.effective_at, CompanyDetails.id)
                    < sa.tuple_(cursor_ts, cursor_id)
                )

            stmt = stmt.order_by(
                CompanyDetails.effective_at.desc(),
                CompanyDetails.id.desc(),
            ).limit(pagination.limit + 1)

            rows = (await conn.execute(stmt)).mappings().all()

        return build_page(
            rows,
            limit=pagination.limit,
            item_builder=lambda row: _to_response(company_id, row),
            cursor_builder=lambda row: encode_keyset_cursor(
                row["effective_at"], row["id"]
            ),
        )

    return router
