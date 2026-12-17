"""Contracts for scoring one application at a time."""

from decimal import Decimal
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

PositiveDecimal = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ModelInput(_Contract):
    """Features with monetary values in the model's currency and units."""

    annual_revenue: PositiveDecimal
    employees: int = Field(strict=True, gt=0)
    requested_amount: PositiveDecimal


class ModelOutput(_Contract):
    """Risk assessment with an optional numerical score."""

    risk_label: Literal["low_risk", "high_risk"]
    risk_score: Annotated[float, Field(strict=True, allow_inf_nan=False)] | None = None


class HeuristicParams(_Contract):
    """Thresholds for revenue per employee and the requested share of revenue."""

    revenue_per_employee_floor: PositiveDecimal
    requested_to_revenue_ceiling: PositiveDecimal


class RiskModel(Protocol):
    """Interface implemented by scoring models."""

    def predict(self, features: ModelInput) -> ModelOutput:
        """Assess the risk of a single application."""
        ...
