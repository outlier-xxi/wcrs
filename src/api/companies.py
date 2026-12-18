"""Business API schemas, database operations, and routes for companies and reference data."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Annotated, Any, Self
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Request, status
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from src.api.errors import ApiError, ErrorCode
from src.api.schemas import StrictRequestModel
from src.common.settings import Settings
from src.db.models import Company, Region, Sector

_TRANSIENT_SQLSTATE_CLASSES = ("08", "53", "57")


def _is_transient_db_error(exc: DBAPIError) -> bool:
    """Return True when a DBAPIError reflects connection, resource, or timeout failure."""
    sqlstate = getattr(exc.orig, "sqlstate", None)
    return isinstance(sqlstate, str) and sqlstate.startswith(
        _TRANSIENT_SQLSTATE_CLASSES
    )


def _is_unique_violation(exc: IntegrityError) -> bool:
    """Return True when an IntegrityError corresponds to PostgreSQL SQLSTATE 23505."""
    return getattr(exc.orig, "sqlstate", None) == "23505"


@asynccontextmanager
async def _db_connection(
    engine: AsyncEngine,
    settings: Settings,
    *,
    transactional: bool = False,
) -> AsyncIterator[AsyncConnection]:
    """Yield an async connection within the HTTP timeout budget, mapping DB outages to 503."""
    try:
        async with asyncio.timeout(settings.http_timeout):
            if transactional:
                async with engine.begin() as conn:
                    yield conn
            else:
                async with engine.connect() as conn:
                    yield conn
    except (
        OperationalError,
        InterfaceError,
        SATimeoutError,
        OSError,
        TimeoutError,
    ) as exc:
        raise ApiError(ErrorCode.DATABASE_UNAVAILABLE) from exc
    except DBAPIError as exc:
        if _is_transient_db_error(exc):
            raise ApiError(ErrorCode.DATABASE_UNAVAILABLE) from exc
        raise


def _normalize_tax_id(value: object) -> object:
    """Trim whitespace and uppercase string Tax IDs before pattern validation."""
    if isinstance(value, str):
        return value.strip().upper()
    return value


def _strip_str(value: object) -> object:
    """Trim whitespace from string inputs while letting Pydantic reject non-strings."""
    if isinstance(value, str):
        return value.strip()
    return value


def _require_non_blank(value: str) -> str:
    """Reject whitespace-only codes while preserving exact characters and leading zeroes."""
    if not value.strip():
        raise PydanticCustomError("string_too_short", "Value cannot be blank.")
    return value


def _reject_non_date_input(value: object) -> object:
    """Reject numeric/boolean timestamps so only ISO 8601 date strings are accepted."""
    if isinstance(value, bool | int | float):
        raise PydanticCustomError("date_type", "Input should be a valid date.")
    return value


def _require_not_future_date(value: date) -> date:
    """Ensure incorporation dates do not exceed the current UTC date."""
    if value > datetime.now(UTC).date():
        raise ValueError("Incorporation date cannot be in the future.")
    return value


def _ensure_utc(value: datetime) -> datetime:
    """Normalize timestamps to UTC for consistent ISO 8601 serialization."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


NormalizedTaxId = Annotated[
    str,
    BeforeValidator(_normalize_tax_id),
    Field(pattern=r"^[A-Z0-9]{9}$"),
]
NonEmptyTrimmedStr = Annotated[
    str,
    BeforeValidator(_strip_str),
    Field(min_length=1),
]
NonBlankCode = Annotated[
    str,
    Field(min_length=1),
    AfterValidator(_require_non_blank),
]
PastOrPresentDate = Annotated[
    date,
    BeforeValidator(_reject_non_date_input),
    AfterValidator(_require_not_future_date),
]
UtcDatetime = Annotated[datetime, AfterValidator(_ensure_utc)]


class RegionItem(BaseModel):
    """Reference region entry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ine_community_code: str
    name: str


class RegionListResponse(BaseModel):
    """Complete ordered list of supported regions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[RegionItem]


class SectorItem(BaseModel):
    """Reference sector entry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    nace_code: str
    name: str


class SectorListResponse(BaseModel):
    """Complete ordered list of supported sectors."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[SectorItem]


class CompanyCreateRequest(StrictRequestModel):
    """Payload to register a new Company."""

    tax_id: NormalizedTaxId
    name: NonEmptyTrimmedStr
    incorporation_date: PastOrPresentDate | None = None
    ine_community_code: NonBlankCode
    nace_code: NonBlankCode


class CompanyLookupRequest(StrictRequestModel):
    """Payload to look up a Company by Tax ID without exposing it in URLs."""

    tax_id: NormalizedTaxId


class CompanyPatchRequest(StrictRequestModel):
    """Payload to update mutable Company registry fields."""

    name: NonEmptyTrimmedStr | None = None
    incorporation_date: PastOrPresentDate | None = None
    ine_community_code: NonBlankCode | None = None
    nace_code: NonBlankCode | None = None

    @field_validator("name", "ine_community_code", "nace_code", mode="before")
    @classmethod
    def reject_explicit_null(cls, value: object) -> object:
        """Reject explicit null for non-nullable Company columns."""
        if value is None:
            raise ValueError("Field cannot be null.")
        return value

    @model_validator(mode="after")
    def require_non_empty_patch(self) -> Self:
        """Reject empty patch payloads with no mutable fields provided."""
        if not self.model_fields_set:
            raise ValueError("At least one mutable field must be provided.")
        return self


class CompanyResponse(BaseModel):
    """Complete public representation of a registered Company."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    company_id: UUID
    tax_id: str
    name: str
    incorporation_date: date | None
    ine_community_code: str
    region_name: str
    nace_code: str
    sector_name: str
    created_at: UtcDatetime
    modified_at: UtcDatetime


async def _resolve_region(
    conn: AsyncConnection, ine_community_code: str
) -> tuple[int, str, str]:
    """Look up a Region by INE code or raise INVALID_REGION."""
    row = (
        await conn.execute(
            sa.select(Region.id, Region.ine_community_code, Region.name).where(
                Region.ine_community_code == ine_community_code
            )
        )
    ).one_or_none()
    if row is None:
        raise ApiError(ErrorCode.INVALID_REGION)
    return row.id, row.ine_community_code, row.name


async def _resolve_sector(
    conn: AsyncConnection, nace_code: str
) -> tuple[int, str, str]:
    """Look up a Sector by NACE code or raise INVALID_SECTOR."""
    row = (
        await conn.execute(
            sa.select(Sector.id, Sector.nace_code, Sector.name).where(
                Sector.nace_code == nace_code
            )
        )
    ).one_or_none()
    if row is None:
        raise ApiError(ErrorCode.INVALID_SECTOR)
    return row.id, row.nace_code, row.name


async def _fetch_company(
    conn: AsyncConnection, predicate: sa.ColumnElement[bool]
) -> CompanyResponse:
    """Load one Company joined with its Region and Sector, or raise COMPANY_NOT_FOUND."""
    stmt = (
        sa.select(
            Company.uuid,
            Company.tax_id,
            Company.name,
            Company.incorporation_date,
            Region.ine_community_code,
            Region.name.label("region_name"),
            Sector.nace_code,
            Sector.name.label("sector_name"),
            Company.created_at,
            Company.modified_at,
        )
        .select_from(Company)
        .join(Region, Company.region_id == Region.id)
        .join(Sector, Company.sector_id == Sector.id)
        .where(predicate)
    )
    row = (await conn.execute(stmt)).one_or_none()
    if row is None:
        raise ApiError(ErrorCode.COMPANY_NOT_FOUND)
    return CompanyResponse(
        company_id=row.uuid,
        tax_id=row.tax_id,
        name=row.name,
        incorporation_date=row.incorporation_date,
        ine_community_code=row.ine_community_code,
        region_name=row.region_name,
        nace_code=row.nace_code,
        sector_name=row.sector_name,
        created_at=row.created_at,
        modified_at=row.modified_at,
    )


def create_companies_router() -> APIRouter:
    """Create Business API routes for companies, regions, and sectors."""
    router = APIRouter()

    @router.post(
        "/companies",
        status_code=status.HTTP_201_CREATED,
        response_model=CompanyResponse,
    )
    async def create_company(
        payload: CompanyCreateRequest, request: Request
    ) -> CompanyResponse:
        """Register a new Company and return its complete public record."""
        engine: AsyncEngine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        async with _db_connection(engine, settings, transactional=True) as conn:
            region_id, ine_code, region_name = await _resolve_region(
                conn, payload.ine_community_code
            )
            sector_id, nace_code, sector_name = await _resolve_sector(
                conn, payload.nace_code
            )
            insert_stmt = (
                sa.insert(Company)
                .values(
                    tax_id=payload.tax_id,
                    name=payload.name,
                    incorporation_date=payload.incorporation_date,
                    region_id=region_id,
                    sector_id=sector_id,
                )
                .returning(
                    Company.uuid,
                    Company.tax_id,
                    Company.name,
                    Company.incorporation_date,
                    Company.created_at,
                    Company.modified_at,
                )
            )
            try:
                created = (await conn.execute(insert_stmt)).one()
            except IntegrityError as exc:
                if _is_unique_violation(exc):
                    raise ApiError(ErrorCode.COMPANY_ALREADY_EXISTS) from exc
                raise

        return CompanyResponse(
            company_id=created.uuid,
            tax_id=created.tax_id,
            name=created.name,
            incorporation_date=created.incorporation_date,
            ine_community_code=ine_code,
            region_name=region_name,
            nace_code=nace_code,
            sector_name=sector_name,
            created_at=created.created_at,
            modified_at=created.modified_at,
        )

    @router.post("/companies/lookup", response_model=CompanyResponse)
    async def lookup_company(
        payload: CompanyLookupRequest, request: Request
    ) -> CompanyResponse:
        """Retrieve a Company by normalized Tax ID."""
        engine: AsyncEngine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        async with _db_connection(engine, settings) as conn:
            return await _fetch_company(conn, Company.tax_id == payload.tax_id)

    @router.get("/companies/{company_id}", response_model=CompanyResponse)
    async def get_company(company_id: UUID, request: Request) -> CompanyResponse:
        """Retrieve a Company by its public UUID."""
        engine: AsyncEngine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        async with _db_connection(engine, settings) as conn:
            return await _fetch_company(conn, Company.uuid == company_id)

    @router.patch("/companies/{company_id}", response_model=CompanyResponse)
    async def patch_company(
        company_id: UUID,
        payload: CompanyPatchRequest,
        request: Request,
    ) -> CompanyResponse:
        """Update allowed mutable Company fields without modifying financial snapshots."""
        engine: AsyncEngine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        async with _db_connection(engine, settings, transactional=True) as conn:
            existing_id = await conn.scalar(
                sa.select(Company.id).where(Company.uuid == company_id)
            )
            if existing_id is None:
                raise ApiError(ErrorCode.COMPANY_NOT_FOUND)

            updates: dict[str, Any] = {"modified_at": sa.func.now()}
            fields = payload.model_fields_set
            if "name" in fields:
                updates["name"] = payload.name
            if "incorporation_date" in fields:
                updates["incorporation_date"] = payload.incorporation_date
            if "ine_community_code" in fields:
                assert payload.ine_community_code is not None
                region_id, _, _ = await _resolve_region(
                    conn, payload.ine_community_code
                )
                updates["region_id"] = region_id
            if "nace_code" in fields:
                assert payload.nace_code is not None
                sector_id, _, _ = await _resolve_sector(conn, payload.nace_code)
                updates["sector_id"] = sector_id

            await conn.execute(
                sa.update(Company).where(Company.id == existing_id).values(**updates)
            )
            return await _fetch_company(conn, Company.id == existing_id)

    @router.get("/regions", response_model=RegionListResponse)
    async def list_regions(request: Request) -> RegionListResponse:
        """Return all regions ordered by INE community code."""
        engine: AsyncEngine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        stmt = sa.select(Region.ine_community_code, Region.name).order_by(
            Region.ine_community_code.asc()
        )
        async with _db_connection(engine, settings) as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return RegionListResponse(
            items=[
                RegionItem(
                    ine_community_code=row["ine_community_code"],
                    name=row["name"],
                )
                for row in rows
            ]
        )

    @router.get("/sectors", response_model=SectorListResponse)
    async def list_sectors(request: Request) -> SectorListResponse:
        """Return all sectors ordered by NACE code."""
        engine: AsyncEngine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        stmt = sa.select(Sector.nace_code, Sector.name).order_by(Sector.nace_code.asc())
        async with _db_connection(engine, settings) as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return SectorListResponse(
            items=[
                SectorItem(nace_code=row["nace_code"], name=row["name"]) for row in rows
            ]
        )

    return router
