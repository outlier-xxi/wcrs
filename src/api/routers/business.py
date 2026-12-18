"""Business API router under /api/v1/business."""

from fastapi import APIRouter

from src.api.companies import create_companies_router
from src.api.company_details import create_company_details_router


def create_business_router() -> APIRouter:
    """Create the Business API router for company and financial snapshot endpoints."""
    router = APIRouter(prefix="/api/v1/business", tags=["business"])
    router.include_router(create_companies_router())
    router.include_router(create_company_details_router())
    return router
