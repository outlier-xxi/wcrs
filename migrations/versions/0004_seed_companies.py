"""Load company records from reference dataset 0.0.1."""

from alembic import op

from migrations.seed_data.companies import seed_companies
from src.common.log import logger

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    """Load company data in Alembic's existing transaction."""
    companies, snapshots = op.run_async(seed_companies)
    logger.info(
        "seed_complete", version="0.0.1", companies=companies, snapshots=snapshots
    )


def downgrade() -> None:
    """Preserve pre-existing companies, later edits and append-only history."""
