"""Shared Pydantic request and error response schemas for the Service API."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class StrictRequestModel(BaseModel):
    """Base model for API requests that rejects unknown fields."""

    model_config = ConfigDict(extra="forbid")


class ErrorDetail(BaseModel):
    """Field-level validation detail returned in error responses."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    code: str
    message: str


class ErrorResponse(BaseModel):
    """Standardized error payload returned by all API surfaces."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    error_code: str
    error_message: str
    request_id: UUID
    retryable: bool
    details: list[ErrorDetail] = Field(default_factory=list)
