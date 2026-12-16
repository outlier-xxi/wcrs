"""risk_scoring_prototype.py

What the Data Science team put together to test whether a quick
revenue/employee heuristic could flag risky applicants. It worked fine
against the dozen rows they hand-picked for the demo. Nobody's run it
against the full export, it's never been served over HTTP, and there's no
plan for what happens when someone tweaks the thresholds below next
month.

Run:  python risk_scoring_prototype.py
"""

import csv
from pathlib import Path

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "raw_applications.csv"

REVENUE_PER_EMPLOYEE_RISK_FLOOR = 40_000  # below this, flag as risky
REQUESTED_TO_REVENUE_RISK_CEILING = 0.20  # above this, flag as risky


def score_row(row: dict) -> str:
    revenue = float(row["annual_revenue"])
    employees = float(row["employees"])
    requested = float(row["requested_amount"])

    revenue_per_employee = revenue / employees
    requested_ratio = requested / revenue

    risky = (
        revenue_per_employee < REVENUE_PER_EMPLOYEE_RISK_FLOOR
        or requested_ratio > REQUESTED_TO_REVENUE_RISK_CEILING
    )
    return "high_risk" if risky else "low_risk"


def main():
    with open(DATA_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                decision = score_row(row)
            except (ValueError, ZeroDivisionError) as exc:
                decision = f"ERROR: {exc}"
            print(row["application_id"], decision)


if __name__ == "__main__":
    main()
