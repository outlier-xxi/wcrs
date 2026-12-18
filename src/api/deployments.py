"""Scoring API schemas, deployment serialization, caching, and readiness checks."""

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from src.api.errors import ApiError, ErrorCode
from src.api.metrics import get_app_metrics
from src.api.pagination import (
    Page,
    PaginationParams,
    build_page,
    decode_keyset_cursor,
    encode_keyset_cursor,
)
from src.api.registry import load_model_version
from src.api.schemas import StrictRequestModel
from src.common.log import logger
from src.common.settings import Settings
from src.db.deployments import ActiveDeploymentRecord, get_active_deployment
from src.db.models import Model, ModelDeployment, ModelVersion
from src.scoring.cache import ModelVersionCache
from src.scoring.contracts import RiskModel
from src.scoring.registry import ModelSmokeTestFailedError, smoke_test_model

_TRANSIENT_SQLSTATE_CLASSES = ("08", "53", "57")
# Fixed 64-bit key ("WCRSDEPL") serializing all model deployment writes in PostgreSQL.
_DEPLOYMENT_ADVISORY_LOCK_KEY = 6287966088022954060


class CreateModelDeploymentRequest(StrictRequestModel):
    """Request body for activating or rolling back to a model version."""

    model_version: UUID
    expected_active_deployment_id: UUID | None


class ModelDeploymentResponse(BaseModel):
    """Public representation of a model deployment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    deployment_id: UUID
    model_version: UUID
    model_id: UUID
    deployed_at: datetime


def _is_transient_db_error(exc: DBAPIError) -> bool:
    """Return True when a DBAPIError reflects connection, resource, or timeout failure."""
    sqlstate = getattr(exc.orig, "sqlstate", None)
    return isinstance(sqlstate, str) and sqlstate.startswith(
        _TRANSIENT_SQLSTATE_CLASSES
    )


@asynccontextmanager
async def _db_connection(
    engine: AsyncEngine,
    settings: Settings,
    *,
    transactional: bool = False,
) -> AsyncIterator[AsyncConnection]:
    """Yield a connection within the HTTP timeout budget, mapping outages to 503."""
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


def _row_to_deployment_response(row: Mapping[str, Any]) -> ModelDeploymentResponse:
    """Build a ModelDeploymentResponse from a database row mapping."""
    deployed_at = row["deployed_at"]
    assert isinstance(deployed_at, datetime)
    return ModelDeploymentResponse(
        deployment_id=row["deployment_id"],
        model_version=row["model_version"],
        model_id=row["model_id"],
        deployed_at=deployed_at.astimezone(UTC),
    )


def _deployments_select() -> sa.Select[Any]:
    """Build the base projection joining deployments, versions, and models."""
    deployments = ModelDeployment.__table__
    versions = ModelVersion.__table__
    models = Model.__table__
    return (
        sa.select(
            deployments.c.id,
            deployments.c.uuid.label("deployment_id"),
            versions.c.version.label("model_version"),
            models.c.uuid.label("model_id"),
            deployments.c.deployed_at,
        )
        .join_from(deployments, versions, deployments.c.model_version_id == versions.c.id)
        .join(models, versions.c.model_id == models.c.id)
    )


async def get_active_model_deployment(request: Request) -> ModelDeploymentResponse:
    """Retrieve the currently active model deployment from PostgreSQL."""
    engine: AsyncEngine = request.app.state.db_engine
    settings: Settings = request.app.state.settings
    async with _db_connection(engine, settings) as conn:
        record = await get_active_deployment(conn)
    if record is None:
        raise ApiError(ErrorCode.MODEL_UNAVAILABLE)
    return ModelDeploymentResponse(
        deployment_id=record.deployment_uuid,
        model_version=record.version.version,
        model_id=record.model_uuid,
        deployed_at=record.deployed_at.astimezone(UTC),
    )


async def get_model_deployment(
    request: Request,
    deployment_id: UUID,
) -> ModelDeploymentResponse:
    """Retrieve a single model deployment by its public UUID."""
    engine: AsyncEngine = request.app.state.db_engine
    settings: Settings = request.app.state.settings
    deployments = ModelDeployment.__table__
    query = _deployments_select().where(deployments.c.uuid == deployment_id)
    async with _db_connection(engine, settings) as conn:
        row = (await conn.execute(query)).mappings().one_or_none()
    if row is None:
        raise ApiError(ErrorCode.MODEL_DEPLOYMENT_NOT_FOUND)
    return _row_to_deployment_response(row)


async def list_model_deployments(
    request: Request,
    pagination: PaginationParams,
    *,
    model_version: UUID | None = None,
    deployed_from: datetime | None = None,
    deployed_to: datetime | None = None,
) -> Page[ModelDeploymentResponse]:
    """List model deployments using descending keyset pagination and optional filters."""
    engine: AsyncEngine = request.app.state.db_engine
    settings: Settings = request.app.state.settings
    deployments = ModelDeployment.__table__
    versions = ModelVersion.__table__

    query = _deployments_select()
    if model_version is not None:
        query = query.where(versions.c.version == model_version)
    if deployed_from is not None:
        query = query.where(deployments.c.deployed_at >= deployed_from.astimezone(UTC))
    if deployed_to is not None:
        query = query.where(deployments.c.deployed_at <= deployed_to.astimezone(UTC))
    if pagination.cursor is not None:
        cursor_ts, cursor_id = decode_keyset_cursor(pagination.cursor)
        query = query.where(
            sa.tuple_(deployments.c.deployed_at, deployments.c.id)
            < sa.tuple_(cursor_ts, cursor_id)
        )
    query = query.order_by(
        deployments.c.deployed_at.desc(), deployments.c.id.desc()
    ).limit(pagination.limit + 1)

    async with _db_connection(engine, settings) as conn:
        rows = (await conn.execute(query)).mappings().all()

    return build_page(
        rows,
        limit=pagination.limit,
        item_builder=_row_to_deployment_response,
        cursor_builder=lambda row: encode_keyset_cursor(row["deployed_at"], row["id"]),
    )


async def deploy_model_version(
    request: Request,
    payload: CreateModelDeploymentRequest,
) -> ModelDeploymentResponse:
    """Verify, smoke-test, and atomically activate or roll back a model version."""
    engine: AsyncEngine = request.app.state.db_engine
    settings: Settings = request.app.state.settings
    versions = ModelVersion.__table__
    models = Model.__table__

    candidate_query = (
        sa.select(versions, models.c.uuid.label("model_uuid"))
        .join_from(versions, models, versions.c.model_id == models.c.id)
        .where(versions.c.version == payload.model_version)
    )
    async with _db_connection(engine, settings) as conn:
        candidate_row = (await conn.execute(candidate_query)).mappings().one_or_none()
    if candidate_row is None:
        raise ApiError(ErrorCode.MODEL_VERSION_NOT_FOUND)

    candidate_data = dict(candidate_row)
    model_uuid = candidate_data.pop("model_uuid")
    candidate_version = ModelVersion(**candidate_data)

    # Verify compatibility, integrity, parameters, initialization, and smoke prediction before locking.
    loaded_model = _verify_load_and_smoke(candidate_version, run_smoke_test=True)

    async with _db_connection(engine, settings, transactional=True) as conn:
        await conn.execute(
            sa.select(sa.func.pg_advisory_xact_lock(_DEPLOYMENT_ADVISORY_LOCK_KEY))
        )
        current_active = await get_active_deployment(conn)
        current_active_uuid = (
            current_active.deployment_uuid if current_active is not None else None
        )
        if current_active_uuid != payload.expected_active_deployment_id:
            raise ApiError(ErrorCode.ACTIVE_DEPLOYMENT_CHANGED)

        insert_stmt = (
            sa.insert(ModelDeployment)
            .values(
                model_version_id=candidate_version.id,
                deployed_at=sa.func.clock_timestamp(),
            )
            .returning(ModelDeployment.uuid, ModelDeployment.deployed_at)
        )
        inserted = (await conn.execute(insert_stmt)).mappings().one()

    cache = getattr(request.app.state, "model_cache", None)
    if isinstance(cache, ModelVersionCache):
        cache.put(candidate_version.version, loaded_model)
    request.app.state.model_ready = True
    metrics = get_app_metrics(request.app)
    if metrics is not None:
        metrics.set_active_model(
            model_version=str(candidate_version.version),
            deployment_id=str(inserted["uuid"]),
        )

    logger.info(
        "model_deployed",
        model_version=str(candidate_version.version),
        deployment_id=str(inserted["uuid"]),
    )
    return ModelDeploymentResponse(
        deployment_id=inserted["uuid"],
        model_version=candidate_version.version,
        model_id=model_uuid,
        deployed_at=inserted["deployed_at"].astimezone(UTC),
    )


async def check_active_model_ready(
    app: FastAPI,
    *,
    log_failure: bool = True,
) -> bool:
    """Verify PostgreSQL connectivity and a usable, smoke-tested active model."""
    engine: AsyncEngine = app.state.db_engine
    settings: Settings = app.state.settings
    cache: ModelVersionCache = app.state.model_cache
    metrics = get_app_metrics(app)
    try:
        async with _db_connection(engine, settings) as conn:
            pinned = await resolve_active_deployment(conn, cache, run_smoke_test=True)
    except ApiError as exc:
        app.state.model_ready = False
        if metrics is not None:
            metrics.clear_active_model()
        if log_failure:
            logger.error("model_loading_failed", error_code=str(exc.code))
        return False
    except (SQLAlchemyError, OSError, TimeoutError):
        app.state.model_ready = False
        if metrics is not None:
            metrics.clear_active_model()
        if log_failure:
            logger.error(
                "model_loading_failed",
                error_code=str(ErrorCode.DATABASE_UNAVAILABLE),
            )
        return False
    app.state.model_ready = True
    if metrics is not None:
        metrics.set_active_model(
            model_version=str(pinned.version_uuid),
            deployment_id=str(pinned.deployment_uuid),
        )
    return True


async def run_model_recovery_loop(app: FastAPI) -> None:
    """Periodically retry active-model verification while the instance is unready."""
    interval: float = app.state.settings.model_recovery_interval
    while True:
        await asyncio.sleep(interval)
        if not getattr(app.state, "model_ready", False):
            await check_active_model_ready(app, log_failure=True)


def _verify_load_and_smoke(
    version: ModelVersion,
    *,
    run_smoke_test: bool = True,
) -> RiskModel:
    """Verify, instantiate, and optionally smoke-test a stored ModelVersion."""
    model = load_model_version(version)
    if run_smoke_test:
        try:
            smoke_test_model(model)
        except ModelSmokeTestFailedError:
            raise ApiError(ErrorCode.MODEL_SMOKE_TEST_FAILED) from None
    return model


@dataclass(frozen=True)
class PinnedDeployment:
    """Active deployment and verified immutable model pinned for one operation."""

    deployment_internal_id: int
    deployment_uuid: UUID
    version_uuid: UUID
    model: RiskModel


async def resolve_active_deployment(
    conn: AsyncConnection,
    cache: ModelVersionCache,
    *,
    run_smoke_test: bool = True,
) -> PinnedDeployment:
    """Resolve active deployment from PostgreSQL, cache version, and pin for caller."""
    try:
        record: ActiveDeploymentRecord | None = await get_active_deployment(conn)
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

    if record is None:
        raise ApiError(ErrorCode.MODEL_UNAVAILABLE)

    version_uuid = record.version.version
    model = cache.get_or_load(
        version_uuid,
        lambda: _verify_load_and_smoke(record.version, run_smoke_test=run_smoke_test),
    )
    return PinnedDeployment(
        deployment_internal_id=record.deployment_id,
        deployment_uuid=record.deployment_uuid,
        version_uuid=version_uuid,
        model=model,
    )
