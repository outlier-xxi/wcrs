"""Shared scoring result read models, queries, and Business API routes."""

from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

import sqlalchemy as sa
import structlog
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine

from src.api.companies import UtcDatetime, db_connection
from src.api.company_details import UtcAwareDatetime
from src.api.errors import ERROR_CATALOGUE, ApiError, ErrorCode
from src.api.pagination import (
    Page,
    PaginationParams,
    PaginationQuery,
    build_page,
    decode_keyset_cursor,
    encode_keyset_cursor,
    validate_date_range,
)
from src.api.scoring_submissions import SourceSystem
from src.common.settings import Settings
from src.db.models import (
    ModelDeployment,
    ModelVersion,
    ScoringResult,
    ScoringSubmission,
)

ExecutionMode = Literal["live", "shadow", "replay"]
ScoringResultStatus = Literal["success", "error"]
RiskLabel = Literal["low_risk", "high_risk"]


class ScoringResultResponse(BaseModel):
    """Public representation of one Scoring result attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_id: UUID
    submission_id: UUID
    model_deployment_id: UUID
    model_version: UUID
    source_system: SourceSystem
    execution_mode: ExecutionMode
    status: ScoringResultStatus
    risk_label: RiskLabel | None
    risk_score: float | None
    error_code: str | None
    error_message: str | None
    latency_ms: int
    created_at: UtcDatetime


def resolve_safe_error_message(
    result_status: str,
    error_code: str | None,
) -> str | None:
    """Return the safe catalogue error message for failed attempts, never raw DB text."""
    if result_status != "error":
        return None
    if error_code is not None:
        try:
            return ERROR_CATALOGUE[ErrorCode(error_code)].error_message
        except ValueError:
            pass
    return ERROR_CATALOGUE[ErrorCode.INTERNAL_ERROR].error_message


def _scoring_results_select() -> sa.Select[Any]:
    """Build the base projection joining scoring results to public UUIDs."""
    return (
        sa.select(
            ScoringResult.id,
            ScoringResult.uuid.label("result_id"),
            ScoringSubmission.uuid.label("submission_id"),
            ModelDeployment.uuid.label("model_deployment_id"),
            ModelVersion.version.label("model_version"),
            ScoringSubmission.source_system,
            ScoringResult.execution_mode,
            ScoringResult.status,
            ScoringResult.risk_label,
            ScoringResult.risk_score,
            ScoringResult.error_code,
            ScoringResult.latency_ms,
            ScoringResult.created_at,
        )
        .select_from(ScoringResult)
        .join(
            ScoringSubmission,
            ScoringResult.scoring_submission_id == ScoringSubmission.id,
        )
        .join(
            ModelDeployment,
            ScoringResult.model_deployment_id == ModelDeployment.id,
        )
        .join(
            ModelVersion,
            ModelDeployment.model_version_id == ModelVersion.id,
        )
    )


def _row_to_scoring_result(row: Mapping[str, Any]) -> ScoringResultResponse:
    """Map a joined ScoringResult row to a safe public ScoringResultResponse."""
    result_status = row["status"]
    error_code = row["error_code"]
    return ScoringResultResponse(
        result_id=row["result_id"],
        submission_id=row["submission_id"],
        model_deployment_id=row["model_deployment_id"],
        model_version=row["model_version"],
        source_system=row["source_system"],
        execution_mode=row["execution_mode"],
        status=result_status,
        risk_label=row["risk_label"],
        risk_score=row["risk_score"],
        error_code=error_code,
        error_message=resolve_safe_error_message(result_status, error_code),
        latency_ms=row["latency_ms"],
        created_at=row["created_at"],
    )


async def list_scoring_results(
    request: Request,
    pagination: PaginationParams,
    *,
    source_system: SourceSystem | None = None,
    cursor_scope: str | None = None,
    submission_id: UUID | None = None,
    result_status: ScoringResultStatus | None = None,
    risk_label: RiskLabel | None = None,
    execution_mode: ExecutionMode | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
) -> Page[ScoringResultResponse]:
    """List scoring results with keyset pagination and optional filters."""
    validate_date_range(created_from, created_to)
    cursor_pos = (
        decode_keyset_cursor(pagination.cursor, expected_scope=cursor_scope)
        if pagination.cursor is not None
        else None
    )

    stmt = _scoring_results_select()
    if source_system is not None:
        stmt = stmt.where(ScoringSubmission.source_system == source_system)
    if submission_id is not None:
        stmt = stmt.where(ScoringSubmission.uuid == submission_id)
    if result_status is not None:
        stmt = stmt.where(ScoringResult.status == result_status)
    if risk_label is not None:
        stmt = stmt.where(ScoringResult.risk_label == risk_label)
    if execution_mode is not None:
        stmt = stmt.where(ScoringResult.execution_mode == execution_mode)
    if created_from is not None:
        stmt = stmt.where(ScoringResult.created_at >= created_from)
    if created_to is not None:
        stmt = stmt.where(ScoringResult.created_at <= created_to)
    if cursor_pos is not None:
        cursor_ts, cursor_id = cursor_pos
        stmt = stmt.where(
            sa.tuple_(ScoringResult.created_at, ScoringResult.id)
            < sa.tuple_(cursor_ts, cursor_id)
        )

    stmt = stmt.order_by(
        ScoringResult.created_at.desc(), ScoringResult.id.desc()
    ).limit(pagination.limit + 1)

    engine: AsyncEngine = request.app.state.db_engine
    settings: Settings = request.app.state.settings
    async with db_connection(engine, settings) as conn:
        rows = (await conn.execute(stmt)).mappings().all()

    return build_page(
        rows,
        limit=pagination.limit,
        item_builder=_row_to_scoring_result,
        cursor_builder=lambda row: encode_keyset_cursor(
            row["created_at"], row["id"], scope=cursor_scope
        ),
    )


async def get_scoring_result(
    request: Request,
    result_id: UUID,
    *,
    source_system: SourceSystem | None = None,
) -> ScoringResultResponse:
    """Retrieve a single scoring result by public UUID and optional source_system scope."""
    stmt = _scoring_results_select().where(ScoringResult.uuid == result_id)
    if source_system is not None:
        stmt = stmt.where(ScoringSubmission.source_system == source_system)

    engine: AsyncEngine = request.app.state.db_engine
    settings: Settings = request.app.state.settings
    async with db_connection(engine, settings) as conn:
        row = (await conn.execute(stmt)).mappings().one_or_none()
    if row is None:
        raise ApiError(ErrorCode.RESULT_NOT_FOUND)
    structlog.contextvars.bind_contextvars(
        submission_id=str(row["submission_id"]),
        result_id=str(row["result_id"]),
    )
    return _row_to_scoring_result(row)


def create_business_scoring_results_router() -> APIRouter:
    """Create Business API routes for source-scoped scoring result reads."""
    router = APIRouter()

    @router.get(
        "/scoring-results",
        response_model=Page[ScoringResultResponse],
    )
    async def list_business_scoring_results(
        request: Request,
        pagination: PaginationQuery,
        source_system: Annotated[SourceSystem, Query()],
        submission_id: Annotated[UUID | None, Query()] = None,
        status: Annotated[ScoringResultStatus | None, Query()] = None,
        risk_label: Annotated[RiskLabel | None, Query()] = None,
        created_from: Annotated[UtcAwareDatetime | None, Query()] = None,
        created_to: Annotated[UtcAwareDatetime | None, Query()] = None,
    ) -> Page[ScoringResultResponse]:
        """List source-scoped scoring results with optional filters and cursor pagination."""
        return await list_scoring_results(
            request,
            pagination,
            source_system=source_system,
            cursor_scope=source_system,
            submission_id=submission_id,
            result_status=status,
            risk_label=risk_label,
            created_from=created_from,
            created_to=created_to,
        )

    @router.get(
        "/scoring-results/{result_id}",
        response_model=ScoringResultResponse,
    )
    async def get_business_scoring_result(
        result_id: UUID,
        request: Request,
        source_system: Annotated[SourceSystem, Query()],
    ) -> ScoringResultResponse:
        """Retrieve a single scoring result scoped to its source_system."""
        return await get_scoring_result(
            request,
            result_id,
            source_system=source_system,
        )

    return router
