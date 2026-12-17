# Model contracts v1

The scoring service calls `RiskModel.predict(features: ModelInput) -> ModelOutput`
for one Application. The service supplies both monetary values in the same currency
and units as the model's revenue per employee threshold.

- `ModelInput` requires positive decimal `annual_revenue` and `requested_amount`
  and a positive integer `employees`.
- `ModelOutput` requires `risk_label` of `low_risk` or `high_risk`.
  The optional `risk_score` must be finite. The prototype returns only a label,
  so its score is null.
- `HeuristicParams` requires a positive decimal `revenue_per_employee_floor`
  and a positive decimal `requested_to_revenue_ceiling` expressed as a ratio
  (0.20 means 20%).

All three schemas reject unknown fields and keep validated values immutable.
Changing threshold values alone does not change the contract.
