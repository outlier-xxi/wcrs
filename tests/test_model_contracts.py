"""Tests for the scoring model contracts."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.prototype.risk_scoring_prototype import score_row
from src.scoring.contracts import HeuristicParams, ModelInput, ModelOutput, RiskModel

FEATURES = {
    "annual_revenue": "400000.10",
    "employees": 10,
    "requested_amount": "80000.02",
}


def test_model_input() -> None:
    """Preserve decimal amounts when loading features."""
    features = ModelInput.model_validate(FEATURES)
    assert features.annual_revenue == Decimal("400000.10")
    assert features.requested_amount == Decimal("80000.02")
    assert features.employees == 10


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("annual_revenue", 0),
        ("annual_revenue", "-0.01"),
        ("annual_revenue", "NaN"),
        ("requested_amount", 0),
        ("requested_amount", "-1"),
        ("requested_amount", "Infinity"),
        ("employees", 0),
        ("employees", -1),
        ("employees", 1.5),
        ("employees", True),
        ("employees", "10"),
        ("tax_id", "B00123456"),
    ],
)
def test_invalid_features(field: str, value: object) -> None:
    """Reject invalid inputs and unrelated application fields before scoring."""
    with pytest.raises(ValidationError) as error:
        ModelInput.model_validate(FEATURES | {field: value})
    assert error.value.errors()[0]["loc"] == (field,)


def test_features_are_immutable() -> None:
    """A model cannot change the features supplied by the scoring service."""
    features = ModelInput.model_validate(FEATURES)
    with pytest.raises(ValidationError):
        features.employees = 20


def test_model_output() -> None:
    """Allow a label alone or a label with a finite score."""
    assert ModelOutput(risk_label="low_risk").risk_score is None
    assert ModelOutput(risk_label="high_risk", risk_score=3.5).risk_score == 3.5


@pytest.mark.parametrize(
    "result",
    [
        {"risk_label": "approved"},
        {"risk_score": 0.5},
        {"risk_label": "high_risk", "risk_score": float("nan")},
        {"risk_label": "low_risk", "risk_score": float("inf")},
        {"risk_label": "low_risk", "risk_score": False},
    ],
)
def test_invalid_predictions(result: dict[str, object]) -> None:
    """Reject missing or unknown labels and invalid scores."""
    with pytest.raises(ValidationError):
        ModelOutput.model_validate(result)


def test_heuristic_params() -> None:
    """Load exact thresholds from serialized model configuration."""
    params = HeuristicParams.model_validate_json(
        '{"revenue_per_employee_floor":40000,"requested_to_revenue_ceiling":"0.20"}'
    )
    assert params.revenue_per_employee_floor == Decimal(40000)
    assert params.requested_to_revenue_ceiling == Decimal("0.20")


@pytest.mark.parametrize(
    "floor, ceiling", [(0, "0.20"), (40000, "-0.1"), (40000, "NaN")]
)
def test_invalid_thresholds(floor: int, ceiling: str) -> None:
    """Both thresholds must be positive and finite."""
    with pytest.raises(ValidationError):
        HeuristicParams(
            revenue_per_employee_floor=Decimal(floor),
            requested_to_revenue_ceiling=Decimal(ceiling),
        )


class PrototypeAdapter:
    """Exercise the contract with the original dictionary-based prototype."""

    def predict(self, features: ModelInput) -> ModelOutput:
        return ModelOutput.model_validate(
            {"risk_label": score_row(features.model_dump())}
        )


@pytest.mark.parametrize(
    ("revenue", "requested", "expected"),
    [
        ("400000", "80000", "low_risk"),
        ("399999.99", "50000", "high_risk"),
        ("400000", "80000.01", "high_risk"),
    ],
)
def test_prototype_predictions(revenue: str, requested: str, expected: str) -> None:
    """Check equality at both thresholds and each independent high-risk condition."""
    model: RiskModel = PrototypeAdapter()
    features = ModelInput(
        annual_revenue=Decimal(revenue),
        employees=10,
        requested_amount=Decimal(requested),
    )
    prediction = model.predict(features)
    assert prediction.risk_label == expected
    assert prediction.risk_score is None
