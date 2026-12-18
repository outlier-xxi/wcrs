"""Shared Pydantic request, timestamp, source-system, and error schemas."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
)
from pydantic_core import PydanticCustomError

SourceSystem = Literal["manual_entry", "legacy_crm", "new_partner_feed"]


def ensure_utc(value: datetime) -> datetime:
    """Normalize timestamps to UTC for consistent ISO 8601 serialization."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _reject_non_datetime_input(value: object) -> object:
    """Reject numeric and boolean inputs so only ISO 8601 timestamps are accepted."""
    if isinstance(value, bool | int | float):
        raise PydanticCustomError(
            "datetime_type",
            "Value must be a valid ISO 8601 timestamp.",
        )
    return value


UtcDatetime = Annotated[datetime, AfterValidator(ensure_utc)]
UtcAwareDatetime = Annotated[
    AwareDatetime,
    BeforeValidator(_reject_non_datetime_input),
    AfterValidator(ensure_utc),
]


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
