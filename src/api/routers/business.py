"""Business API router under /api/v1/business."""

from fastapi import APIRouter


def create_business_router() -> APIRouter:
    """Create the Business API router."""
    return APIRouter(prefix="/api/v1/business", tags=["business"])
