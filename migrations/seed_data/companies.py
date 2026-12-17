"""Load companies and snapshots for revision 0004."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import MetaData, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from migrations.seed_data import read_rows


async def seed_companies(connection: AsyncConnection) -> tuple[int, int]:
    """Resolve natural keys and insert missing rows in the migration transaction."""
    companies = read_rows("companies", 139)
    snapshots = read_rows("company_details", 139)
    tax_ids = {row["tax_id"] for row in companies}
    if len(tax_ids) != len(companies) or tax_ids != {s["tax_id"] for s in snapshots}:
        raise ValueError("Expected one seed snapshot per unique company tax ID")

    metadata = MetaData()
    await connection.run_sync(
        metadata.reflect, only=["regions", "sectors", "companies", "company_details"]
    )
    region = metadata.tables["regions"]
    sector = metadata.tables["sectors"]
    company = metadata.tables["companies"]
    details = metadata.tables["company_details"]
    regions = dict(
        (
            await connection.execute(select(region.c.ine_community_code, region.c.id))
        ).all()
    )
    sectors = dict(
        (await connection.execute(select(sector.c.nace_code, sector.c.id))).all()
    )
    for row in companies:
        row["region_id"] = regions[row.pop("ine_community_code")]
        row["sector_id"] = sectors[row.pop("nace_code")]
        if row["incorporation_date"] is not None:
            row["incorporation_date"] = date.fromisoformat(row["incorporation_date"])

    new_companies = await connection.scalars(
        insert(company)
        .on_conflict_do_nothing(index_elements=[company.c.tax_id])
        .returning(company.c.id),
        companies,
    )
    # Include existing companies without updating their current registry entries.
    lookup = select(company.c.tax_id, company.c.id).where(company.c.tax_id.in_(tax_ids))
    ids = dict((await connection.execute(lookup)).all())
    for row in snapshots:
        row["company_id"] = ids[row.pop("tax_id")]
        row["effective_at"] = datetime.fromisoformat(row["effective_at"])
        row["annual_revenue"] = Decimal(row["annual_revenue"])
        if row["annual_ebitda"] is not None:
            row["annual_ebitda"] = Decimal(row["annual_ebitda"])

    new_snapshots = await connection.scalars(
        insert(details).on_conflict_do_nothing().returning(details.c.id),
        snapshots,
    )
    return len(new_companies.all()), len(new_snapshots.all())
