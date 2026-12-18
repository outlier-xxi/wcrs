"""Business API router under /api/v1/business."""

from fastapi import APIRouter

from src.api.companies import create_companies_router
from src.api.company_details import create_company_details_router
from src.api.scoring_results import create_business_scoring_results_router
from src.api.scoring_submissions import create_scoring_submissions_router


def create_business_router() -> APIRouter:
    """Create the Business API router."""
    router = APIRouter(prefix="/api/v1/business", tags=["business"])
    router.include_router(create_companies_router())
    router.include_router(create_company_details_router())
    router.include_router(create_scoring_submissions_router())
    router.include_router(create_business_scoring_results_router())
    return router
