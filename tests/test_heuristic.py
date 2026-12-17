"""Model behavior at and around the initial thresholds."""

from decimal import Decimal

import pytest

from src.scoring.contracts import HeuristicParams, ModelInput, RiskModel
from src.scoring.heuristic import HeuristicRiskModel


@pytest.mark.parametrize(
    "revenue,requested,ceiling,expected",
    [
        ("400000", "80000", "0.20", "low_risk"),
        ("399999.99", "50000", "0.20", "high_risk"),
        ("400000", "80000.01", "0.20", "high_risk"),
        ("400000", "80000", "0.19", "high_risk"),
    ],
)
def test_heuristic(revenue: str, requested: str, ceiling: str, expected: str) -> None:
    """Both strict comparisons respect the model version's parameters."""
    model: RiskModel = HeuristicRiskModel(
        HeuristicParams(
            revenue_per_employee_floor=Decimal(40000),
            requested_to_revenue_ceiling=Decimal(ceiling),
        )
    )
    result = model.predict(
        ModelInput(
            annual_revenue=Decimal(revenue),
            requested_amount=Decimal(requested),
            employees=10,
        )
    )
    assert result.risk_label == expected
    assert result.risk_score is None
