"""Scoring API schemas and PostgreSQL persistence for the model registry."""

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import Request
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from src.api.errors import ApiError, ErrorCode, translate_validation_errors
from src.api.pagination import (
    Page,
    PaginationParams,
    build_page,
    decode_keyset_cursor,
    encode_keyset_cursor,
)
from src.api.schemas import StrictRequestModel
from src.common.log import logger
from src.db.models import Model, ModelVersion
from src.scoring.contracts import RiskModel
from src.scoring.registry import (
    IncompatibleModelImplementationError,
    InvalidModelParametersError,
    ModelIntegrityCheckFailedError,
    ModelLoadingFailedError,
    UnsupportedModelImplementationError,
    get_implementation_by_key,
    prepare_model_version_params,
    verify_and_load_model_version,
)

TrimmedNonBlankStr = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1)
]


class CreateModelRequest(StrictRequestModel):
    """Request body for registering a new model."""

    name: TrimmedNonBlankStr
    family: Literal["heuristic"]


class ModelResponse(BaseModel):
    """Public representation of a registered model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_id: UUID
    name: str
    family: str
    created_at: datetime


class CreateModelVersionRequest(StrictRequestModel):
    """Request body for registering an immutable model version."""

    model_id: UUID
    implementation: str
    training_dataset_version: TrimmedNonBlankStr
    params: dict[str, Any]


class ModelVersionResponse(BaseModel):
    """Public representation of a registered immutable model version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version_id: UUID
    model_id: UUID
    implementation: str
    code_version: str
    training_dataset_version: str
    params: dict[str, Any]
    artifact_format: str
    artifact_uri: str | None
    artifact_hash: str
    created_at: datetime


def _is_unique_violation(exc: IntegrityError) -> bool:
    """Return whether an IntegrityError represents PostgreSQL SQLSTATE 23505."""
    return getattr(exc.orig, "sqlstate", None) == "23505"


def _row_to_model_response(row: Mapping[str, Any]) -> ModelResponse:
    """Build a ModelResponse from a database row mapping."""
    created_at = row["created_at"]
    assert isinstance(created_at, datetime)
    return ModelResponse(
        model_id=row["uuid"],
        name=row["name"],
        family=row["family"],
        created_at=created_at.astimezone(UTC),
    )


def _row_to_model_version_response(row: Mapping[str, Any]) -> ModelVersionResponse:
    """Build a ModelVersionResponse from a database row mapping."""
    created_at = row["created_at"]
    assert isinstance(created_at, datetime)
    return ModelVersionResponse(
        version_id=row["version"],
        model_id=row["model_id"],
        implementation=row["implementation"],
        code_version=row["code_version"],
        training_dataset_version=row["training_dataset_version"],
        params=dict(row["params"]),
        artifact_format=row["artifact_format"],
        artifact_uri=row["artifact_uri"],
        artifact_hash=bytes(row["artifact_hash"]).hex(),
        created_at=created_at.astimezone(UTC),
    )


def _engine_and_timeout(request: Request) -> tuple[AsyncEngine, float]:
    """Return the app database engine and HTTP timeout budget."""
    return request.app.state.db_engine, request.app.state.settings.http_timeout


def load_model_version(version: ModelVersion | Mapping[str, Any]) -> RiskModel:
    """Verify compatibility, integrity, and parameters for a stored ModelVersion."""
    fields = version if isinstance(version, Mapping) else {
        "implementation": version.implementation,
        "code_version": version.code_version,
        "params": version.params,
        "artifact_hash": version.artifact_hash,
        "artifact_format": version.artifact_format,
        "artifact_uri": version.artifact_uri,
    }
    try:
        return verify_and_load_model_version(
            implementation=fields["implementation"],
            code_version=fields["code_version"],
            params=fields["params"],
            artifact_hash=fields["artifact_hash"],
            artifact_format=fields["artifact_format"],
            artifact_uri=fields["artifact_uri"],
        )
    except UnsupportedModelImplementationError:
        raise ApiError(ErrorCode.UNSUPPORTED_MODEL_IMPLEMENTATION) from None
    except IncompatibleModelImplementationError:
        raise ApiError(ErrorCode.INCOMPATIBLE_MODEL_IMPLEMENTATION) from None
    except ModelIntegrityCheckFailedError:
        raise ApiError(ErrorCode.MODEL_INTEGRITY_CHECK_FAILED) from None
    except InvalidModelParametersError as exc:
        raise ApiError(
            ErrorCode.INVALID_MODEL_PARAMETERS,
            details=translate_validation_errors(
                exc.validation_error, field_prefix="params"
            ),
        ) from None
    except ModelLoadingFailedError:
        raise ApiError(ErrorCode.MODEL_LOADING_FAILED) from None


async def register_model(
    request: Request,
    payload: CreateModelRequest,
) -> ModelResponse:
    """Insert a new model into PostgreSQL, rejecting duplicate names."""
    engine, timeout = _engine_and_timeout(request)
    stmt = (
        sa.insert(Model)
        .values(name=payload.name, family=payload.family)
        .returning(Model.uuid, Model.name, Model.family, Model.created_at)
    )
    try:
        async with asyncio.timeout(timeout), engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
    except IntegrityError as exc:
        if _is_unique_violation(exc):
            raise ApiError(ErrorCode.MODEL_ALREADY_EXISTS) from None
        raise
    except (OperationalError, TimeoutError, OSError):
        raise ApiError(ErrorCode.DATABASE_UNAVAILABLE) from None
    return _row_to_model_response(row)


async def list_models(
    request: Request,
    pagination: PaginationParams,
) -> Page[ModelResponse]:
    """List registered models using deterministic descending keyset pagination."""
    engine, timeout = _engine_and_timeout(request)
    models = Model.__table__
    query = sa.select(
        models.c.id,
        models.c.uuid,
        models.c.name,
        models.c.family,
        models.c.created_at,
    )
    if pagination.cursor is not None:
        cursor_ts, cursor_id = decode_keyset_cursor(pagination.cursor)
        query = query.where(
            sa.tuple_(models.c.created_at, models.c.id)
            < sa.tuple_(cursor_ts, cursor_id)
        )
    query = query.order_by(models.c.created_at.desc(), models.c.id.desc()).limit(
        pagination.limit + 1
    )
    try:
        async with asyncio.timeout(timeout), engine.connect() as conn:
            rows = (await conn.execute(query)).mappings().all()
    except (OperationalError, TimeoutError, OSError):
        raise ApiError(ErrorCode.DATABASE_UNAVAILABLE) from None
    return build_page(
        rows,
        limit=pagination.limit,
        item_builder=_row_to_model_response,
        cursor_builder=lambda row: encode_keyset_cursor(row["created_at"], row["id"]),
    )


async def get_model(request: Request, model_id: UUID) -> ModelResponse:
    """Retrieve a single registered model by its public UUID."""
    engine, timeout = _engine_and_timeout(request)
    query = sa.select(
        Model.uuid,
        Model.name,
        Model.family,
        Model.created_at,
    ).where(Model.uuid == model_id)
    try:
        async with asyncio.timeout(timeout), engine.connect() as conn:
            row = (await conn.execute(query)).mappings().one_or_none()
    except (OperationalError, TimeoutError, OSError):
        raise ApiError(ErrorCode.DATABASE_UNAVAILABLE) from None
    if row is None:
        raise ApiError(ErrorCode.MODEL_NOT_FOUND)
    return _row_to_model_response(row)


async def register_model_version(
    request: Request,
    payload: CreateModelVersionRequest,
) -> ModelVersionResponse:
    """Validate and append an immutable model version without changing active deployment."""
    try:
        impl_spec = get_implementation_by_key(payload.implementation)
    except UnsupportedModelImplementationError:
        raise ApiError(ErrorCode.UNSUPPORTED_MODEL_IMPLEMENTATION) from None

    try:
        serialized_params, artifact_hash = prepare_model_version_params(
            impl_spec, payload.params
        )
    except InvalidModelParametersError as exc:
        raise ApiError(
            ErrorCode.INVALID_MODEL_PARAMETERS,
            details=translate_validation_errors(
                exc.validation_error, field_prefix="params"
            ),
        ) from None

    engine, timeout = _engine_and_timeout(request)
    model_lookup = sa.select(Model.id, Model.uuid, Model.family).where(
        Model.uuid == payload.model_id
    )
    try:
        async with asyncio.timeout(timeout), engine.begin() as conn:
            model_row = (await conn.execute(model_lookup)).mappings().one_or_none()
            if model_row is None:
                raise ApiError(ErrorCode.MODEL_NOT_FOUND)
            if model_row["family"] != impl_spec.family:
                raise ApiError(ErrorCode.UNSUPPORTED_MODEL_IMPLEMENTATION)

            insert_stmt = (
                sa.insert(ModelVersion)
                .values(
                    model_id=model_row["id"],
                    implementation=impl_spec.qualified_name,
                    code_version=impl_spec.code_version,
                    params=serialized_params,
                    artifact_uri=None,
                    artifact_hash=artifact_hash,
                    artifact_format="json",
                    training_dataset_version=payload.training_dataset_version,
                )
                .returning(
                    ModelVersion.version,
                    ModelVersion.implementation,
                    ModelVersion.code_version,
                    ModelVersion.training_dataset_version,
                    ModelVersion.params,
                    ModelVersion.artifact_format,
                    ModelVersion.artifact_uri,
                    ModelVersion.artifact_hash,
                    ModelVersion.created_at,
                )
            )
            inserted = (await conn.execute(insert_stmt)).mappings().one()
    except (OperationalError, TimeoutError, OSError):
        raise ApiError(ErrorCode.DATABASE_UNAVAILABLE) from None

    logger.info(
        "model_version_registered",
        model_id=str(model_row["uuid"]),
        model_version=str(inserted["version"]),
        implementation=inserted["implementation"],
        code_version=inserted["code_version"],
    )
    return _row_to_model_version_response({**inserted, "model_id": model_row["uuid"]})


def _model_versions_select() -> sa.Select[Any]:
    """Build the base projection joining model_versions with public model UUIDs."""
    versions = ModelVersion.__table__
    models = Model.__table__
    return sa.select(
        versions.c.id,
        versions.c.version,
        models.c.uuid.label("model_id"),
        versions.c.implementation,
        versions.c.code_version,
        versions.c.training_dataset_version,
        versions.c.params,
        versions.c.artifact_format,
        versions.c.artifact_uri,
        versions.c.artifact_hash,
        versions.c.created_at,
    ).join_from(versions, models, versions.c.model_id == models.c.id)


async def list_model_versions(
    request: Request,
    pagination: PaginationParams,
    *,
    model_id: UUID | None = None,
) -> Page[ModelVersionResponse]:
    """List model versions with cursor pagination and optional model UUID filtering."""
    engine, timeout = _engine_and_timeout(request)
    versions = ModelVersion.__table__
    models = Model.__table__
    query = _model_versions_select()
    if model_id is not None:
        query = query.where(models.c.uuid == model_id)
    if pagination.cursor is not None:
        cursor_ts, cursor_id = decode_keyset_cursor(pagination.cursor)
        query = query.where(
            sa.tuple_(versions.c.created_at, versions.c.id)
            < sa.tuple_(cursor_ts, cursor_id)
        )
    query = query.order_by(versions.c.created_at.desc(), versions.c.id.desc()).limit(
        pagination.limit + 1
    )
    try:
        async with asyncio.timeout(timeout), engine.connect() as conn:
            rows = (await conn.execute(query)).mappings().all()
    except (OperationalError, TimeoutError, OSError):
        raise ApiError(ErrorCode.DATABASE_UNAVAILABLE) from None
    return build_page(
        rows,
        limit=pagination.limit,
        item_builder=_row_to_model_version_response,
        cursor_builder=lambda row: encode_keyset_cursor(row["created_at"], row["id"]),
    )


async def get_model_version(
    request: Request,
    version_id: UUID,
) -> ModelVersionResponse:
    """Retrieve a single registered model version by its public UUID."""
    engine, timeout = _engine_and_timeout(request)
    versions = ModelVersion.__table__
    query = _model_versions_select().where(versions.c.version == version_id)
    try:
        async with asyncio.timeout(timeout), engine.connect() as conn:
            row = (await conn.execute(query)).mappings().one_or_none()
    except (OperationalError, TimeoutError, OSError):
        raise ApiError(ErrorCode.DATABASE_UNAVAILABLE) from None
    if row is None:
        raise ApiError(ErrorCode.MODEL_VERSION_NOT_FOUND)
    return _row_to_model_version_response(row)
