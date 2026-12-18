"""Scoring API raw predictions and shared synchronous model execution."""

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from src.api.db import db_connection
from src.api.deployments import resolve_active_deployment
from src.api.errors import ApiError, ErrorCode
from src.api.metrics import get_app_metrics
from src.api.money import (
    CurrencyCode,
    EurAmount,
    PositiveEurAmount,
    require_eur,
)
from src.api.registry import load_model_version
from src.api.schemas import StrictRequestModel
from src.common.settings import Settings
from src.db.models import ModelVersion
from src.scoring.cache import ModelVersionCache
from src.scoring.contracts import ModelInput, ModelOutput, RiskModel


class RawPredictionRequest(StrictRequestModel):
    """Payload for a raw prediction independent of any Scoring submission."""

    annual_revenue: EurAmount
    employees: int = Field(strict=True, gt=0)
    requested_amount: PositiveEurAmount
    currency: CurrencyCode
    model_version: UUID | None = None


class RawPredictionResponse(BaseModel):
    """Raw prediction outcome with the resolved model version UUID."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    risk_label: Literal["low_risk", "high_risk"]
    risk_score: float | None
    model_version: UUID


class ScoringExecutionError(Exception):
    """Model input, execution, timeout, or output failure with measured latency."""

    def __init__(
        self,
        error_code: ErrorCode,
        latency_ms: int,
        duration_seconds: float = 0.0,
    ) -> None:
        self.error_code = error_code
        self.latency_ms = latency_ms
        self.duration_seconds = duration_seconds
        super().__init__(error_code.value)


@dataclass(frozen=True)
class ModelExecutionResult:
    """Validated model output together with sub-millisecond and ms elapsed timings."""

    output: ModelOutput
    latency_ms: int
    duration_seconds: float


def _validate_model_output(raw_output: object) -> ModelOutput:
    """Validate model output against the ModelOutput contract."""
    if isinstance(raw_output, ModelOutput):
        return ModelOutput.model_validate(
            {"risk_label": raw_output.risk_label, "risk_score": raw_output.risk_score}
        )
    return ModelOutput.model_validate(raw_output)


def execute_risk_model(
    model: RiskModel,
    *,
    annual_revenue: Decimal,
    employees: int,
    requested_amount: Decimal,
    model_timeout: float,
    http_deadline: float,
) -> ModelExecutionResult:
    """Validate ModelInput, run synchronous prediction under deadline, and validate output."""
    scoring_started = time.monotonic()
    model_deadline = min(scoring_started + model_timeout, http_deadline)

    def _elapsed() -> tuple[int, float]:
        """Compute rounded millisecond latency and raw seconds since scoring started."""
        duration_seconds = max(0.0, time.monotonic() - scoring_started)
        return max(0, round(duration_seconds * 1000)), duration_seconds

    try:
        model_input = ModelInput(
            annual_revenue=annual_revenue,
            employees=employees,
            requested_amount=requested_amount,
        )
    except ValidationError as exc:
        latency_ms, duration_seconds = _elapsed()
        raise ScoringExecutionError(
            ErrorCode.MODEL_INPUT_INVALID, latency_ms, duration_seconds
        ) from exc

    if time.monotonic() > model_deadline:
        latency_ms, duration_seconds = _elapsed()
        raise ScoringExecutionError(
            ErrorCode.MODEL_TIMEOUT, latency_ms, duration_seconds
        )

    try:
        raw_output = model.predict(model_input)
    except Exception as exc:
        code = (
            ErrorCode.MODEL_TIMEOUT
            if time.monotonic() > model_deadline
            else ErrorCode.MODEL_EXECUTION_FAILED
        )
        latency_ms, duration_seconds = _elapsed()
        raise ScoringExecutionError(code, latency_ms, duration_seconds) from exc

    if time.monotonic() > model_deadline:
        latency_ms, duration_seconds = _elapsed()
        raise ScoringExecutionError(
            ErrorCode.MODEL_TIMEOUT, latency_ms, duration_seconds
        )

    try:
        validated_output = _validate_model_output(raw_output)
    except ValidationError as exc:
        latency_ms, duration_seconds = _elapsed()
        raise ScoringExecutionError(
            ErrorCode.MODEL_OUTPUT_INVALID, latency_ms, duration_seconds
        ) from exc

    latency_ms, duration_seconds = _elapsed()
    return ModelExecutionResult(
        output=validated_output,
        latency_ms=latency_ms,
        duration_seconds=duration_seconds,
    )


async def predict_raw(
    request: Request,
    payload: RawPredictionRequest,
) -> RawPredictionResponse:
    """Evaluate a raw prediction using an explicit or active model version without persistence."""
    request_started = time.monotonic()
    metrics = get_app_metrics(request.app)
    try:
        require_eur(payload.currency)

        engine: AsyncEngine = request.app.state.db_engine
        settings: Settings = request.app.state.settings
        cache: ModelVersionCache = request.app.state.model_cache
        http_deadline = request_started + settings.http_timeout

        versions = ModelVersion.__table__
        async with db_connection(engine, settings, deadline=http_deadline) as conn:
            if payload.model_version is None:
                pinned = await resolve_active_deployment(conn, cache)
                version_uuid = pinned.version_uuid
                model = pinned.model
            else:
                row = (
                    await conn.execute(
                        sa.select(versions).where(
                            versions.c.version == payload.model_version
                        )
                    )
                ).mappings().one_or_none()
                if row is None:
                    raise ApiError(ErrorCode.MODEL_VERSION_NOT_FOUND)
                version_uuid = row["version"]
                model = cache.get_or_load(
                    version_uuid,
                    lambda: load_model_version(row),
                )

        try:
            execution = execute_risk_model(
                model,
                annual_revenue=payload.annual_revenue,
                employees=payload.employees,
                requested_amount=payload.requested_amount,
                model_timeout=settings.model_timeout,
                http_deadline=http_deadline,
            )
            prediction = execution.output
        except ScoringExecutionError as exc:
            raise ApiError(exc.error_code) from None
    except ApiError:
        if metrics is not None:
            metrics.record_raw_prediction(status="error")
        raise

    if metrics is not None:
        metrics.record_raw_prediction(status="success")
    return RawPredictionResponse(
        risk_label=prediction.risk_label,
        risk_score=prediction.risk_score,
        model_version=version_uuid,
    )
