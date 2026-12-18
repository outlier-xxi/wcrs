"""Scoring API router under /api/v1/scoring."""

from fastapi import APIRouter


def create_scoring_router() -> APIRouter:
    """Create the Scoring API router."""
    return APIRouter(prefix="/api/v1/scoring", tags=["scoring"])
