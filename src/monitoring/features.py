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


@dataclass(frozen=True)
class FeatureDefinition:
    """Canonical feature metadata and deterministic scalar transformation."""

    name: str
    description: str
    source_columns: tuple[str, ...]
    transform: Callable[[FeatureObservation], float]


def _positive_finite_float(value: Decimal | float, *, field_name: str) -> float:
    """Convert a numeric field to float64 and ensure it is finite and positive."""
    scalar = float(value)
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


FEATURE_DEFINITIONS: dict[str, FeatureDefinition] = {
    "requested_amount": FeatureDefinition(
        name="requested_amount",
        description="Requested working capital amount in EUR.",
        source_columns=("requested_amount",),
        transform=_transform_requested_amount,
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
