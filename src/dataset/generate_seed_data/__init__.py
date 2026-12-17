"""Load company records from reference dataset 0.0.1."""

import hashlib
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, Field
from sqlalchemy import MetaData, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

VERSION = "0.0.1"
DATASET_DIR = Path("data/dataset") / VERSION
EFFECTIVE_AT = datetime(2025, 12, 31, tzinfo=UTC)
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
    return rows


async def seed_companies(
    connection: AsyncConnection, rows: list[SeedRow]
) -> tuple[int, int]:
    """Insert missing companies and snapshots within the caller's transaction."""
    # Resolve the tables as they exist at revision 0004, independent of later models.
    metadata = MetaData()
    await connection.run_sync(
        metadata.reflect, only=["regions", "sectors", "companies", "company_details"]
    )
    region = metadata.tables["regions"]
    sector = metadata.tables["sectors"]
    company = metadata.tables["companies"]
    details = metadata.tables["company_details"]
    regions = dict((await connection.execute(select(region.c.name, region.c.id))).all())
    sectors = dict(
        (await connection.execute(select(sector.c.nace_code, sector.c.id))).all()
    )
    companies = [
        {
            "tax_id": row.tax_id,
            "name": row.company_name,
            "incorporation_date": row.incorporation_date,
            "region_id": regions[row.region],
            "sector_id": sectors[NACE_BY_ACTIVITY[row.sector]],
        }
        for row in rows
    ]
    new_companies = await connection.scalars(
        insert(company)
        .on_conflict_do_nothing(index_elements=[company.c.tax_id])
        .returning(company.c.id),
        companies,
    )
    # Include existing companies without updating their current registry entries.
    lookup = select(company.c.tax_id, company.c.id).where(
        company.c.tax_id.in_([row.tax_id for row in rows])
    )
    ids = dict((await connection.execute(lookup)).all())
    snapshots = [
        {
            "company_id": ids[row.tax_id],
            "effective_at": EFFECTIVE_AT,
            "employees": row.employees,
            "annual_revenue": row.annual_revenue,
            "annual_ebitda": row.annual_ebitda,
            "currency": "EUR",
            "source": "seed_data",
        }
        for row in rows
    ]
    new_snapshots = await connection.scalars(
        insert(details).on_conflict_do_nothing().returning(details.c.id),
        snapshots,
    )
    return len(new_companies.all()), len(new_snapshots.all())
