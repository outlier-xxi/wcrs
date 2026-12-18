"""Scoring API router under /api/v1/scoring."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, status

from src.api.pagination import Page, PaginationQuery
from src.api.registry import (
    CreateModelRequest,
    CreateModelVersionRequest,
    ModelResponse,
    ModelVersionResponse,
    get_model,
    get_model_version,
    list_model_versions,
    list_models,
    register_model,
    register_model_version,
)


def create_scoring_router() -> APIRouter:
    """Create the Scoring API router."""
    router = APIRouter(prefix="/api/v1/scoring", tags=["scoring"])

    @router.post("/models", status_code=status.HTTP_201_CREATED)
    async def create_model_endpoint(
        request: Request,
        payload: CreateModelRequest,
    ) -> ModelResponse:
        """Register a new risk model."""
        return await register_model(request, payload)

    @router.get("/models")
    async def list_models_endpoint(
        request: Request,
        pagination: PaginationQuery,
    ) -> Page[ModelResponse]:
        """List registered models with cursor pagination."""
        return await list_models(request, pagination)

    @router.get("/models/{model_id}")
    async def get_model_endpoint(
        request: Request,
        model_id: UUID,
    ) -> ModelResponse:
        """Retrieve a single registered model by UUID."""
        return await get_model(request, model_id)

    @router.post("/model-versions", status_code=status.HTTP_201_CREATED)
    async def create_model_version_endpoint(
        request: Request,
        payload: CreateModelVersionRequest,
    ) -> ModelVersionResponse:
        """Register an immutable model version without altering active deployment."""
        return await register_model_version(request, payload)

    @router.get("/model-versions")
    async def list_model_versions_endpoint(
        request: Request,
        pagination: PaginationQuery,
        model_id: Annotated[UUID | None, Query()] = None,
    ) -> Page[ModelVersionResponse]:
        """List registered model versions with cursor pagination and optional model filter."""
        return await list_model_versions(request, pagination, model_id=model_id)

    @router.get("/model-versions/{version_id}")
    async def get_model_version_endpoint(
        request: Request,
        version_id: UUID,
    ) -> ModelVersionResponse:
        """Retrieve a single registered model version by UUID."""
        return await get_model_version(request, version_id)

    return router
