"""Shared feature definitions and transformations used offline and in production."""

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal

import numpy as np
from numpy.typing import NDArray


@dataclass(frozen=True)
class FeatureObservation:
    """Raw input fields for a single reference or live scoring observation."""

    requested_amount: Decimal | float
    employees: int | Decimal | float
    annual_revenue: Decimal | float


@dataclass(frozen=True)
class FeatureDefinition:
    """Canonical feature metadata and deterministic scalar transformation."""

    name: str
    description: str
    source_columns: tuple[str, ...]
    transform: Callable[[FeatureObservation], float]


def _positive_finite_float(value: Decimal | float, *, field_name: str) -> float:
    """Convert a numeric field to float64 and ensure it is finite and positive."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field_name} must be a positive finite number")
    try:
        scalar = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a positive finite number") from exc
    if not math.isfinite(scalar):
        raise ValueError(f"{field_name} must be finite")
    if scalar <= 0.0:
        raise ValueError(f"{field_name} must be positive")
    return scalar


def _transform_requested_amount(observation: FeatureObservation) -> float:
    """Extract requested working capital amount as a positive finite float."""
    return _positive_finite_float(
        observation.requested_amount, field_name="requested_amount"
    )


def _transform_employees(observation: FeatureObservation) -> float:
    """Extract employee count as a positive finite float."""
    return _positive_finite_float(observation.employees, field_name="employees")


def _transform_annual_revenue(observation: FeatureObservation) -> float:
    """Extract annual revenue as a positive finite float."""
    return _positive_finite_float(
        observation.annual_revenue, field_name="annual_revenue"
    )


def _transform_revenue_per_employee(observation: FeatureObservation) -> float:
    """Compute annual_revenue / employees using validated positive finite inputs."""
    revenue = _positive_finite_float(
        observation.annual_revenue, field_name="annual_revenue"
    )
    employees = _positive_finite_float(observation.employees, field_name="employees")
    return _positive_finite_float(
        revenue / employees, field_name="revenue_per_employee"
    )


def _transform_requested_to_revenue(observation: FeatureObservation) -> float:
    """Compute requested_amount / annual_revenue using validated positive finite inputs."""
    requested = _positive_finite_float(
        observation.requested_amount, field_name="requested_amount"
    )
    revenue = _positive_finite_float(
        observation.annual_revenue, field_name="annual_revenue"
    )
    return _positive_finite_float(
        requested / revenue, field_name="requested_to_revenue"
    )


FEATURE_DEFINITIONS: dict[str, FeatureDefinition] = {
    "requested_amount": FeatureDefinition(
        name="requested_amount",
        description="Requested working capital amount in EUR.",
        source_columns=("requested_amount",),
        transform=_transform_requested_amount,
    ),
    "employees": FeatureDefinition(
        name="employees",
        description="Company employee headcount from the linked snapshot.",
        source_columns=("employees",),
        transform=_transform_employees,
    ),
    "annual_revenue": FeatureDefinition(
        name="annual_revenue",
        description="Company annual revenue in EUR from the linked snapshot.",
        source_columns=("annual_revenue",),
        transform=_transform_annual_revenue,
    ),
    "revenue_per_employee": FeatureDefinition(
        name="revenue_per_employee",
        description="Annual revenue divided by employee count (EUR per employee).",
        source_columns=("annual_revenue", "employees"),
        transform=_transform_revenue_per_employee,
    ),
    "requested_to_revenue": FeatureDefinition(
        name="requested_to_revenue",
        description="Requested working capital amount divided by annual revenue.",
        source_columns=("requested_amount", "annual_revenue"),
        transform=_transform_requested_to_revenue,
    ),
}


def extract_feature_values(
    observations: Sequence[FeatureObservation],
    feature_name: str,
) -> NDArray[np.float64]:
    """Apply the shared feature transformation across a sequence of observations."""
    definition = FEATURE_DEFINITIONS.get(feature_name)
    if definition is None:
        raise ValueError(f"Unknown feature: {feature_name}")
    if not observations:
        return np.empty(0, dtype=np.float64)
    return np.asarray(
        [definition.transform(obs) for obs in observations],
        dtype=np.float64,
    )
