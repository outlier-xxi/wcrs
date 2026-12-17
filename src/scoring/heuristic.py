"""Working capital risk heuristic."""

from dataclasses import dataclass

from src.scoring.contracts import HeuristicParams, ModelInput, ModelOutput


@dataclass(frozen=True)
class HeuristicRiskModel:
    """Classify a request using the thresholds of a particular model version."""

    params: HeuristicParams

    def predict(self, features: ModelInput) -> ModelOutput:
        """Flag low revenue per employee or a high requested share of revenue."""
        revenue = features.annual_revenue
        risky = (
            revenue < self.params.revenue_per_employee_floor * features.employees
            or features.requested_amount
            > self.params.requested_to_revenue_ceiling * revenue
        )
        return ModelOutput(risk_label="high_risk" if risky else "low_risk")
