"""Generate the initial Alembic JSONL files from reference dataset 0.0.1."""

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[2]
VERSION = "0.0.1"
DATASET_DIR = ROOT / "data/dataset" / VERSION
SEED_DIR = ROOT / "migrations/seed_data"
INE_BY_REGION = {
    "Andalucia": "01",
    "Catalunya": "09",
    "Valencia": "10",
    "Galicia": "12",
    "Madrid": "13",
    "Pais Vasco": "16",
}
SECTOR_NAMES = {
    "C": "Manufacturing",
    "F": "Construction",
    "G": "Wholesale and retail trade",
    "K": "Telecommunications and information technology",
    "N": "Professional, scientific and technical activities",
}
NACE_BY_ACTIVITY = {
    "Food Manufacturing": "C",
    "Food & Beverage Manufacturing": "C",
    "Building & Construction": "F",
    "Construction": "F",
    "Retail": "G",
    "Retail Trade": "G",
    "Retail / Wholesale": "G",
    "Information Technology": "K",
    "IT Services": "K",
    "IT / Software": "K",
    "Business Consulting": "N",
    "Consultancy": "N",
    "Management Consultancy": "N",
}
MODEL = {"name": "Working capital risk", "family": "heuristic"}
MODEL_VERSION = {
    "version": "01a28607-4fe5-7155-bc94-3bc911114feb",
    "implementation": "src.scoring.heuristic.HeuristicRiskModel",
    "code_version": "b096312b22570259027a8ee147d312bffec8d7ca",
    "training_dataset_version": VERSION,
    "artifact_format": "json",
    "params": {
        "revenue_per_employee_floor": "40000",
        "requested_to_revenue_ceiling": "0.20",
    },
}


class SeedRow(BaseModel):
    """Company fields from one reference application."""

    tax_id: str = Field(pattern=r"^[A-Z0-9]+$")
    company_name: str = Field(min_length=1)
    incorporation_date: date | None
    region: str
    sector: str
    employees: int = Field(strict=True, gt=0)
    annual_revenue: Decimal = Field(max_digits=18, decimal_places=2)
    annual_ebitda: Decimal | None = Field(max_digits=18, decimal_places=2)


def read_dataset(directory: Path = DATASET_DIR) -> list[SeedRow]:
    """Verify the manifest and reject ambiguous snapshots before writing."""
    stats = json.loads((directory / "stats.json").read_bytes())
    data = (directory / "dataset.jsonl").read_bytes()
    lines = data.splitlines()
    if stats.get("version") != VERSION:
        raise ValueError(f"Expected reference dataset {VERSION}")
    if not lines or len(lines) != stats.get("row_count"):
        raise ValueError("Invalid reference dataset row count")
    if hashlib.sha256(data).hexdigest() != stats.get("sha256"):
        raise ValueError("Invalid reference dataset SHA-256")
    rows = [
        SeedRow.model_validate(json.loads(line, parse_float=Decimal)) for line in lines
    ]
    if len({row.tax_id for row in rows}) != len(rows):
        raise ValueError("Multiple snapshots for one tax ID at the same effective time")
    if unknown := {row.sector for row in rows} - NACE_BY_ACTIVITY.keys():
        raise ValueError(f"Unmapped activities: {sorted(unknown)}")
    if unknown := {row.region for row in rows} - INE_BY_REGION.keys():
        raise ValueError(f"Unmapped regions: {sorted(unknown)}")
    return rows


def generate(dataset_dir: Path = DATASET_DIR, output_dir: Path = SEED_DIR) -> None:
    """Write deterministic seed rows using natural keys and exact decimal strings."""
    rows = read_dataset(dataset_dir)
    regions = sorted({row.region for row in rows}, key=INE_BY_REGION.__getitem__)
    sectors = sorted({NACE_BY_ACTIVITY[row.sector] for row in rows})
    seeds = {
        "regions": [
            {"name": name, "ine_community_code": INE_BY_REGION[name]}
            for name in regions
        ],
        "sectors": [
            {"nace_code": code, "name": SECTOR_NAMES[code]} for code in sectors
        ],
        "models": [MODEL],
        "model_versions": [MODEL_VERSION],
        "companies": [
            {
                "tax_id": row.tax_id,
                "name": row.company_name,
                "incorporation_date": row.incorporation_date,
                "ine_community_code": INE_BY_REGION[row.region],
                "nace_code": NACE_BY_ACTIVITY[row.sector],
            }
            for row in rows
        ],
        "company_details": [
            {
                "tax_id": row.tax_id,
                "effective_at": "2025-12-31T00:00:00+00:00",
                "employees": row.employees,
                "annual_revenue": row.annual_revenue,
                "annual_ebitda": row.annual_ebitda,
                "currency": "EUR",
                "source": "seed_data",
            }
            for row in rows
        ],
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    for table, records in seeds.items():
        with (output_dir / f"{table}.jsonl").open(
            "w", encoding="utf-8", newline="\n"
        ) as file:
            for record in records:
                file.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


if __name__ == "__main__":
    generate()
