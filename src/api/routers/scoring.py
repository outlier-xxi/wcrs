"""Scoring API router under /api/v1/scoring."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, status
from pydantic import AwareDatetime

from src.api.deployments import (
    CreateModelDeploymentRequest,
    ModelDeploymentResponse,
    deploy_model_version,
    get_active_model_deployment,
    get_model_deployment,
    list_model_deployments,
)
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

    @router.post("/model-deployments", status_code=status.HTTP_201_CREATED)
    async def create_model_deployment_endpoint(
        request: Request,
        payload: CreateModelDeploymentRequest,
    ) -> ModelDeploymentResponse:
        """Verify, smoke-test, and activate or roll back to a model version."""
        return await deploy_model_version(request, payload)

    @router.get("/model-deployments")
    async def list_model_deployments_endpoint(
        request: Request,
        pagination: PaginationQuery,
        model_version: Annotated[UUID | None, Query()] = None,
        deployed_from: Annotated[AwareDatetime | None, Query()] = None,
        deployed_to: Annotated[AwareDatetime | None, Query()] = None,
    ) -> Page[ModelDeploymentResponse]:
        """List model deployments with cursor pagination and optional filters."""
        return await list_model_deployments(
            request,
            pagination,
            model_version=model_version,
            deployed_from=deployed_from,
            deployed_to=deployed_to,
        )

    @router.get("/model-deployments/active")
    async def get_active_model_deployment_endpoint(
        request: Request,
    ) -> ModelDeploymentResponse:
        """Retrieve the currently active model deployment."""
        return await get_active_model_deployment(request)

    @router.get("/model-deployments/{deployment_id}")
    async def get_model_deployment_endpoint(
        request: Request,
        deployment_id: UUID,
    ) -> ModelDeploymentResponse:
        """Retrieve a single model deployment by UUID."""
        return await get_model_deployment(request, deployment_id)

    return router
