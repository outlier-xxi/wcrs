"""Seed company records once the database has been migrated."""

import asyncio

from sqlalchemy.ext.asyncio import create_async_engine

from src.common.log import logger
from src.common.settings import Settings
from src.dataset.generate_seed_data import VERSION, read_dataset, seed_companies


async def main() -> None:
    """Validate the mounted dataset and commit both inserts together."""
    rows = read_dataset()
    engine = create_async_engine(Settings().database_url, hide_parameters=True)
    try:
        async with engine.begin() as connection:
            companies, snapshots = await seed_companies(connection, rows)
        logger.info(
            "seed_complete", version=VERSION, companies=companies, snapshots=snapshots
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
