"""Business API schemas, persistence, and live scoring for scoring submissions."""

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

import sqlalchemy as sa
import structlog
from fastapi import APIRouter, Header, Query, Request, Response, status
from pydantic import (
    UUID7,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
)
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from src.api.company_details import resolve_company_details
from src.api.db import db_connection, is_unique_violation
from src.api.deployments import PinnedDeployment, resolve_active_deployment
from src.api.errors import ERROR_CATALOGUE, ApiError, ErrorCode
from src.api.metrics import get_app_metrics
from src.api.money import (
    CurrencyCode,
    EurOutputAmount,
    PositiveEurAmount,
    format_eur_decimal,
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
from src.api.predictions import (
    ScoringExecutionError,
    execute_risk_model,
)
from src.api.schemas import (
    SourceSystem,
    StrictRequestModel,
    UtcAwareDatetime,
    UtcDatetime,
    ensure_utc,
)
from src.common.log import logger
from src.common.settings import Settings
from src.db.deployments import get_active_deployment
from src.db.models import (
    Company,
    CompanyDetails,
    ModelDeployment,
    ModelVersion,
    ScoringResult,
    ScoringSubmission,
)
from src.scoring.cache import ModelVersionCache
from src.scoring.contracts import ModelOutput

StrictBool = Annotated[bool, Field(strict=True)]


def _strip_external_id(value: object) -> object:
    """Trim surrounding whitespace on string IDs while preserving case."""
    if isinstance(value, str):
        return value.strip()
    return value


ExternalApplicationId = Annotated[
    str,
    BeforeValidator(_strip_external_id),
    Field(min_length=1, max_length=128),
]


class CreateScoringSubmissionRequest(StrictRequestModel):
    """Payload to submit an Application for synchronous live risk scoring."""

    source_system: SourceSystem
    external_application_id: ExternalApplicationId
    company_id: UUID
    requested_amount: PositiveEurAmount
    currency: CurrencyCode
    fast_review_required: StrictBool = False
    referred_by_partner_channel: StrictBool = False
    company_details_id: UUID | None = None


class ScoringSubmissionResponse(BaseModel):
    """Public live scoring response combining submission, result, and model version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    submission_id: UUID
    result_id: UUID
    external_application_id: str
    source_system: SourceSystem
    risk_label: Literal["low_risk", "high_risk"]
    risk_score: float | None
    model_version: UUID
    scored_at: UtcDatetime


class ScoringSubmissionDetailResponse(BaseModel):
    """Public representation of a persisted Scoring submission."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    submission_id: UUID
    company_id: UUID
    company_details_id: UUID
    idempotency_key: UUID
    external_application_id: str
    source_system: SourceSystem
    requested_amount: EurOutputAmount
    currency: str
    fast_review_required: bool
    referred_by_partner_channel: bool
    created_at: UtcDatetime


@dataclass(frozen=True)
class _SubmissionIdentity:
    """Committed ScoringSubmission record needed for Step 2 scoring or replay."""

    id: int
    uuid: UUID
    external_application_id: str
    source_system: SourceSystem
    company_details_id: int
    requested_amount: Decimal
    fast_review_required: bool
    created_here: bool


@dataclass(frozen=True)
class _SnapshotFigures:
    """Financial snapshot figures loaded for a committed submission."""

    employees: int
    annual_revenue: Decimal


def compute_request_hash(payload: CreateScoringSubmissionRequest) -> bytes:
    """Compute the 32-byte SHA-256 hash of a normalized, validated submission request."""
    canonical = {
        "source_system": payload.source_system,
        "external_application_id": payload.external_application_id,
        "company_id": str(payload.company_id),
        "requested_amount": format_eur_decimal(payload.requested_amount),
        "currency": payload.currency,
        "fast_review_required": payload.fast_review_required,
        "referred_by_partner_channel": payload.referred_by_partner_channel,
        "company_details_id": (
            str(payload.company_details_id)
            if payload.company_details_id is not None
            else None
        ),
    }
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).digest()


def _application_lock_key(source_system: str, external_application_id: str) -> str:
    """Encode (source_system, external_application_id) unambiguously for advisory locking."""
    return json.dumps(
        [source_system, external_application_id],
        separators=(",", ":"),
        ensure_ascii=False,
    )


async def _fetch_submission_by_key(
    conn: AsyncConnection,
    source_system: SourceSystem,
    idempotency_key: UUID,
    request_hash: bytes,
) -> _SubmissionIdentity | None:
    """Look up an existing submission by (source_system, idempotency_key) and verify hash."""
    row = (
        await conn.execute(
            sa.select(
                ScoringSubmission.id,
                ScoringSubmission.uuid,
                ScoringSubmission.external_application_id,
                ScoringSubmission.source_system,
                ScoringSubmission.company_details_id,
                ScoringSubmission.requested_amount,
                ScoringSubmission.fast_review_required,
                ScoringSubmission.request_hash,
            ).where(
                ScoringSubmission.source_system == source_system,
                ScoringSubmission.idempotency_key == idempotency_key,
            )
        )
    ).mappings().one_or_none()
    if row is None:
        return None
    structlog.contextvars.bind_contextvars(submission_id=str(row["uuid"]))
    if not hmac.compare_digest(bytes(row["request_hash"]), request_hash):
        logger.warning(
            "idempotency_conflict",
            source_system=source_system,
            submission_id=str(row["uuid"]),
        )
        raise ApiError(ErrorCode.IDEMPOTENCY_CONFLICT)
    return _SubmissionIdentity(
        id=row["id"],
        uuid=row["uuid"],
        external_application_id=row["external_application_id"],
        source_system=row["source_system"],
        company_details_id=row["company_details_id"],
        requested_amount=row["requested_amount"],
        fast_review_required=row["fast_review_required"],
        created_here=False,
    )


async def _ensure_submission_committed(
    engine: AsyncEngine,
    settings: Settings,
    payload: CreateScoringSubmissionRequest,
    idempotency_key: UUID,
    request_hash: bytes,
    *,
    deadline: float | None = None,
) -> _SubmissionIdentity:
    """Resolve an existing submission or commit a new eligible submission (Transaction 1)."""
    lock_key = _application_lock_key(
        payload.source_system, payload.external_application_id
    )
    try:
        async with db_connection(
            engine, settings, transactional=True, deadline=deadline
        ) as conn:
            # Resolve idempotent retries before looking up current snapshots or models.
            existing = await _fetch_submission_by_key(
                conn, payload.source_system, idempotency_key, request_hash
            )
            if existing is not None:
                return existing

            # Serialize simultaneous first submissions for the same upstream Application.
            await conn.execute(
                sa.select(
                    sa.func.pg_advisory_xact_lock(
                        sa.func.hashtextextended(lock_key, sa.cast(0, pg.BIGINT))
                    )
                )
            )
            # Re-check under the lock in case a concurrent identical request just committed.
            existing = await _fetch_submission_by_key(
                conn, payload.source_system, idempotency_key, request_hash
            )
            if existing is not None:
                return existing

            bound_company_uuid = await conn.scalar(
                sa.select(Company.uuid)
                .select_from(ScoringSubmission)
                .join(
                    CompanyDetails,
                    ScoringSubmission.company_details_id == CompanyDetails.id,
                )
                .join(Company, CompanyDetails.company_id == Company.id)
                .where(
                    ScoringSubmission.source_system == payload.source_system,
                    ScoringSubmission.external_application_id
                    == payload.external_application_id,
                )
                .limit(1)
            )
            if bound_company_uuid is not None and bound_company_uuid != payload.company_id:
                raise ApiError(ErrorCode.APPLICATION_COMPANY_CONFLICT)

            company_internal_id = await conn.scalar(
                sa.select(Company.id).where(Company.uuid == payload.company_id)
            )
            if company_internal_id is None:
                raise ApiError(ErrorCode.COMPANY_NOT_FOUND)

            if await get_active_deployment(conn) is None:
                raise ApiError(ErrorCode.MODEL_UNAVAILABLE)

            receipt_time = await conn.scalar(sa.select(sa.func.clock_timestamp()))
            assert isinstance(receipt_time, datetime)
            snapshot = await resolve_company_details(
                conn,
                company_internal_id,
                as_of=ensure_utc(receipt_time),
                company_details_id=payload.company_details_id,
            )

            inserted = (
                await conn.execute(
                    sa.insert(ScoringSubmission)
                    .values(
                        external_application_id=payload.external_application_id,
                        company_details_id=snapshot.id,
                        created_at=receipt_time,
                        idempotency_key=idempotency_key,
                        request_hash=request_hash,
                        requested_amount=payload.requested_amount,
                        currency=payload.currency,
                        fast_review_required=payload.fast_review_required,
                        referred_by_partner_channel=payload.referred_by_partner_channel,
                        source_system=payload.source_system,
                    )
                    .returning(
                        ScoringSubmission.id,
                        ScoringSubmission.uuid,
                        ScoringSubmission.external_application_id,
                        ScoringSubmission.source_system,
                        ScoringSubmission.company_details_id,
                        ScoringSubmission.requested_amount,
                        ScoringSubmission.fast_review_required,
                    )
                )
            ).mappings().one()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        async with db_connection(engine, settings, deadline=deadline) as conn:
            committed = await _fetch_submission_by_key(
                conn, payload.source_system, idempotency_key, request_hash
            )
        assert committed is not None
        return committed

    structlog.contextvars.bind_contextvars(submission_id=str(inserted["uuid"]))
    logger.info(
        "scoring_submission_created",
        source_system=inserted["source_system"],
        submission_id=str(inserted["uuid"]),
    )
    return _SubmissionIdentity(
        id=inserted["id"],
        uuid=inserted["uuid"],
        external_application_id=inserted["external_application_id"],
        source_system=inserted["source_system"],
        company_details_id=inserted["company_details_id"],
        requested_amount=inserted["requested_amount"],
        fast_review_required=inserted["fast_review_required"],
        created_here=True,
    )


async def _fetch_live_success(
    conn: AsyncConnection,
    submission: _SubmissionIdentity,
) -> ScoringSubmissionResponse | None:
    """Return the committed live success response for a submission if one exists."""
    row = (
        await conn.execute(
            sa.select(
                ScoringResult.uuid.label("result_id"),
                ScoringResult.risk_label,
                ScoringResult.risk_score,
                ScoringResult.created_at.label("scored_at"),
                ModelVersion.version.label("model_version"),
            )
            .select_from(ScoringResult)
            .join(
                ModelDeployment,
                ScoringResult.model_deployment_id == ModelDeployment.id,
            )
            .join(
                ModelVersion,
                ModelDeployment.model_version_id == ModelVersion.id,
            )
            .where(
                ScoringResult.scoring_submission_id == submission.id,
                ScoringResult.execution_mode == "live",
                ScoringResult.status == "success",
            )
            .limit(1)
        )
    ).mappings().one_or_none()
    if row is None:
        return None
    return ScoringSubmissionResponse(
        submission_id=submission.uuid,
        result_id=row["result_id"],
        external_application_id=submission.external_application_id,
        source_system=submission.source_system,
        risk_label=row["risk_label"],
        risk_score=row["risk_score"],
        model_version=row["model_version"],
        scored_at=row["scored_at"],
    )


async def _check_prior_live_outcome(
    conn: AsyncConnection,
    submission: _SubmissionIdentity,
) -> ScoringSubmissionResponse | None:
    """Return committed live success, raise non-retryable error, or return None to score."""
    existing_success = await _fetch_live_success(conn, submission)
    if existing_success is not None:
        structlog.contextvars.bind_contextvars(
            result_id=str(existing_success.result_id)
        )
        return existing_success

    latest_attempt = (
        await conn.execute(
            sa.select(
                ScoringResult.uuid,
                ScoringResult.status,
                ScoringResult.error_code,
            )
            .where(
                ScoringResult.scoring_submission_id == submission.id,
                ScoringResult.execution_mode == "live",
            )
            .order_by(ScoringResult.created_at.desc(), ScoringResult.id.desc())
            .limit(1)
        )
    ).mappings().one_or_none()
    if latest_attempt is not None and latest_attempt["status"] == "error":
        error_code = ErrorCode(latest_attempt["error_code"])
        if not ERROR_CATALOGUE[error_code].retryable:
            structlog.contextvars.bind_contextvars(
                result_id=str(latest_attempt["uuid"])
            )
            raise ApiError(error_code)
    return None


async def _persist_live_success(
    engine: AsyncEngine,
    settings: Settings,
    submission: _SubmissionIdentity,
    pinned: PinnedDeployment,
    prediction: ModelOutput,
    latency_ms: int,
    *,
    deadline: float | None = None,
) -> tuple[ScoringSubmissionResponse, bool]:
    """Persist a live success or return the winning committed success on uq_live_success."""
    try:
        async with db_connection(
            engine, settings, transactional=True, deadline=deadline
        ) as conn:
            inserted = (
                await conn.execute(
                    sa.insert(ScoringResult)
                    .values(
                        scoring_submission_id=submission.id,
                        model_deployment_id=pinned.deployment_internal_id,
                        execution_mode="live",
                        risk_score=prediction.risk_score,
                        risk_label=prediction.risk_label,
                        status="success",
                        error_code=None,
                        error_message=None,
                        latency_ms=latency_ms,
                    )
                    .returning(ScoringResult.uuid, ScoringResult.created_at)
                )
            ).mappings().one()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        async with db_connection(engine, settings, deadline=deadline) as conn:
            winner = await _fetch_live_success(conn, submission)
        assert winner is not None
        structlog.contextvars.bind_contextvars(result_id=str(winner.result_id))
        logger.info(
            "idempotency_replayed",
            source_system=submission.source_system,
            submission_id=str(submission.uuid),
            result_id=str(winner.result_id),
        )
        return winner, False

    structlog.contextvars.bind_contextvars(result_id=str(inserted["uuid"]))
    logger.info(
        "scoring_succeeded",
        source_system=submission.source_system,
        submission_id=str(submission.uuid),
        result_id=str(inserted["uuid"]),
        model_version=str(pinned.version_uuid),
        model_deployment_id=str(pinned.deployment_uuid),
        risk_label=prediction.risk_label,
        duration_ms=latency_ms,
    )
    return (
        ScoringSubmissionResponse(
            submission_id=submission.uuid,
            result_id=inserted["uuid"],
            external_application_id=submission.external_application_id,
            source_system=submission.source_system,
            risk_label=prediction.risk_label,
            risk_score=prediction.risk_score,
            model_version=pinned.version_uuid,
            scored_at=inserted["created_at"],
        ),
        True,
    )


async def _persist_live_failure_and_check_winner(
    engine: AsyncEngine,
    settings: Settings,
    submission: _SubmissionIdentity,
    pinned: PinnedDeployment,
    error_code: ErrorCode,
    latency_ms: int,
    *,
    deadline: float | None = None,
) -> ScoringSubmissionResponse | None:
    """Persist a sanitized failed attempt and return any visible committed live success."""
    safe_message = ERROR_CATALOGUE[error_code].error_message
    async with db_connection(
        engine, settings, transactional=True, deadline=deadline
    ) as conn:
        inserted = (
            await conn.execute(
                sa.insert(ScoringResult)
                .values(
                    scoring_submission_id=submission.id,
                    model_deployment_id=pinned.deployment_internal_id,
                    execution_mode="live",
                    risk_score=None,
                    risk_label=None,
                    status="error",
                    error_code=error_code.value,
                    error_message=safe_message,
                    latency_ms=latency_ms,
                )
                .returning(ScoringResult.uuid)
            )
        ).mappings().one()

    structlog.contextvars.bind_contextvars(result_id=str(inserted["uuid"]))
    logger.error(
        "scoring_failed",
        source_system=submission.source_system,
        submission_id=str(submission.uuid),
        result_id=str(inserted["uuid"]),
        model_version=str(pinned.version_uuid),
        model_deployment_id=str(pinned.deployment_uuid),
        error_code=error_code.value,
        fast_review_required=submission.fast_review_required,
        duration_ms=latency_ms,
    )

    async with db_connection(engine, settings, deadline=deadline) as conn:
        winner = await _fetch_live_success(conn, submission)
    if winner is not None:
        structlog.contextvars.bind_contextvars(result_id=str(winner.result_id))
        logger.info(
            "idempotency_replayed",
            source_system=submission.source_system,
            submission_id=str(submission.uuid),
            result_id=str(winner.result_id),
        )
    return winner


def _submission_detail_select() -> sa.Select[Any]:
    """Build the base projection for source-scoped scoring submission reads."""
    return (
        sa.select(
            ScoringSubmission.id,
            ScoringSubmission.uuid.label("submission_id"),
            Company.uuid.label("company_id"),
            CompanyDetails.uuid.label("company_details_id"),
            ScoringSubmission.idempotency_key,
            ScoringSubmission.external_application_id,
            ScoringSubmission.source_system,
            ScoringSubmission.requested_amount,
            ScoringSubmission.currency,
            ScoringSubmission.fast_review_required,
            ScoringSubmission.referred_by_partner_channel,
            ScoringSubmission.created_at,
        )
        .select_from(ScoringSubmission)
        .join(
            CompanyDetails,
            ScoringSubmission.company_details_id == CompanyDetails.id,
        )
        .join(Company, CompanyDetails.company_id == Company.id)
    )


def _row_to_submission_detail(row: Mapping[str, Any]) -> ScoringSubmissionDetailResponse:
    """Map a database row mapping to a public ScoringSubmissionDetailResponse."""
    return ScoringSubmissionDetailResponse(
        submission_id=row["submission_id"],
        company_id=row["company_id"],
        company_details_id=row["company_details_id"],
        idempotency_key=row["idempotency_key"],
        external_application_id=row["external_application_id"],
        source_system=row["source_system"],
        requested_amount=row["requested_amount"],
        currency=row["currency"],
        fast_review_required=row["fast_review_required"],
        referred_by_partner_channel=row["referred_by_partner_channel"],
        created_at=row["created_at"],
    )


def create_scoring_submissions_router() -> APIRouter:
    """Create Business API routes for live scoring submissions."""
    router = APIRouter()

    @router.get(
        "/scoring-submissions",
        response_model=Page[ScoringSubmissionDetailResponse],
    )
    async def list_scoring_submissions(
        request: Request,
        pagination: PaginationQuery,
        source_system: Annotated[SourceSystem, Query()],
        external_application_id: Annotated[ExternalApplicationId | None, Query()] = None,
        company_id: Annotated[UUID | None, Query()] = None,
        created_from: Annotated[UtcAwareDatetime | None, Query()] = None,
        created_to: Annotated[UtcAwareDatetime | None, Query()] = None,
    ) -> Page[ScoringSubmissionDetailResponse]:
        """List source-scoped scoring submissions with optional filters and cursor pagination."""
        validate_date_range(created_from, created_to)
        cursor_pos = (
            decode_keyset_cursor(pagination.cursor, expected_scope=source_system)
            if pagination.cursor is not None
            else None
        )

        stmt = _submission_detail_select().where(
            ScoringSubmission.source_system == source_system
        )
        if external_application_id is not None:
            stmt = stmt.where(
                ScoringSubmission.external_application_id == external_application_id
            )
        if company_id is not None:
            stmt = stmt.where(Company.uuid == company_id)
        if created_from is not None:
            stmt = stmt.where(ScoringSubmission.created_at >= created_from)
        if created_to is not None:
            stmt = stmt.where(ScoringSubmission.created_at <= created_to)
        if cursor_pos is not None:
            cursor_ts, cursor_id = cursor_pos
            stmt = stmt.where(
                sa.tuple_(ScoringSubmission.created_at, ScoringSubmission.id)
                < sa.tuple_(cursor_ts, cursor_id)
            )

        stmt = stmt.order_by(
            ScoringSubmission.created_at.desc(), ScoringSubmission.id.desc()
        ).limit(pagination.limit + 1)

        engine: AsyncEngine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        async with db_connection(engine, settings) as conn:
            rows = (await conn.execute(stmt)).mappings().all()

        return build_page(
            rows,
            limit=pagination.limit,
            item_builder=_row_to_submission_detail,
            cursor_builder=lambda row: encode_keyset_cursor(
                row["created_at"], row["id"], scope=source_system
            ),
        )

    @router.get(
        "/scoring-submissions/{submission_id}",
        response_model=ScoringSubmissionDetailResponse,
    )
    async def get_scoring_submission(
        submission_id: UUID,
        request: Request,
        source_system: Annotated[SourceSystem, Query()],
    ) -> ScoringSubmissionDetailResponse:
        """Retrieve a single scoring submission scoped by its source_system."""
        stmt = _submission_detail_select().where(
            ScoringSubmission.uuid == submission_id,
            ScoringSubmission.source_system == source_system,
        )
        engine: AsyncEngine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        async with db_connection(engine, settings) as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        if row is None:
            raise ApiError(ErrorCode.SUBMISSION_NOT_FOUND)
        structlog.contextvars.bind_contextvars(submission_id=str(row["submission_id"]))
        return _row_to_submission_detail(row)

    @router.post(
        "/scoring-submissions",
        status_code=status.HTTP_201_CREATED,
        response_model=ScoringSubmissionResponse,
        responses={status.HTTP_200_OK: {"model": ScoringSubmissionResponse}},
    )
    async def create_scoring_submission(
        payload: CreateScoringSubmissionRequest,
        request: Request,
        response: Response,
        idempotency_key: Annotated[UUID7, Header(alias="Idempotency-Key")],
    ) -> ScoringSubmissionResponse:
        """Validate, persist, and synchronously score an Application submission."""
        request_started = time.monotonic()
        require_eur(payload.currency)
        request_hash = compute_request_hash(payload)

        engine: AsyncEngine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        cache: ModelVersionCache = request.app.state.model_cache
        metrics = get_app_metrics(request.app)
        http_deadline = request_started + settings.http_timeout

        submission = await _ensure_submission_committed(
            engine,
            settings,
            payload,
            idempotency_key,
            request_hash,
            deadline=http_deadline,
        )

        # Step 2: recheck prior outcomes, then load pinned snapshot and active deployment.
        async with db_connection(engine, settings, deadline=http_deadline) as conn:
            existing = await _check_prior_live_outcome(conn, submission)
            if existing is not None:
                logger.info(
                    "idempotency_replayed",
                    source_system=submission.source_system,
                    submission_id=str(submission.uuid),
                    result_id=str(existing.result_id),
                )
                if metrics is not None:
                    metrics.record_idempotency_replay(
                        source_system=submission.source_system
                    )
                response.status_code = status.HTTP_200_OK
                return existing

            snap_row = (
                await conn.execute(
                    sa.select(
                        CompanyDetails.employees, CompanyDetails.annual_revenue
                    ).where(CompanyDetails.id == submission.company_details_id)
                )
            ).one()
            snapshot = _SnapshotFigures(
                employees=snap_row.employees,
                annual_revenue=snap_row.annual_revenue,
            )
            pinned = await resolve_active_deployment(conn, cache)

        try:
            execution = execute_risk_model(
                pinned.model,
                annual_revenue=snapshot.annual_revenue,
                employees=snapshot.employees,
                requested_amount=submission.requested_amount,
                model_timeout=settings.model_timeout,
                http_deadline=http_deadline,
            )
        except ScoringExecutionError as exc:
            winner = await _persist_live_failure_and_check_winner(
                engine,
                settings,
                submission,
                pinned,
                exc.error_code,
                exc.latency_ms,
                deadline=http_deadline,
            )
            if metrics is not None:
                metrics.record_scoring_error(
                    source_system=submission.source_system,
                    error_code=exc.error_code.value,
                    duration_seconds=exc.duration_seconds,
                )
            if winner is not None:
                if metrics is not None:
                    metrics.record_idempotency_replay(
                        source_system=submission.source_system
                    )
                response.status_code = status.HTTP_200_OK
                return winner
            raise ApiError(exc.error_code) from None

        result_response, committed_here = await _persist_live_success(
            engine,
            settings,
            submission,
            pinned,
            execution.output,
            execution.latency_ms,
            deadline=http_deadline,
        )
        if metrics is not None:
            metrics.record_scoring_success(
                source_system=submission.source_system,
                risk_label=result_response.risk_label,
                duration_seconds=execution.duration_seconds,
                committed_here=committed_here,
            )
            if not committed_here:
                metrics.record_idempotency_replay(
                    source_system=submission.source_system
                )
        if not (submission.created_here and committed_here):
            response.status_code = status.HTTP_200_OK
        return result_response

    return router
