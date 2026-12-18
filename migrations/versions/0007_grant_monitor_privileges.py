"""Grant read-only SELECT privileges to the drift monitor role."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy_declarative_extensions.dialects.postgresql import Grant

revision = "0007"
down_revision = "0006"

PG_ROLES = sa.table("pg_roles", sa.column("rolname", pg.TEXT()), schema="pg_catalog")
MONITOR_SELECT = Grant.new("SELECT", to="wcrs_monitor").on_tables(
    "public.models",
    "public.model_versions",
    "public.model_deployments",
    "public.company_details",
    "public.scoring_submissions",
    "public.scoring_results",
)


def _monitor_role_exists() -> bool:
    """Return True when the cluster defines the wcrs_monitor role."""
    exists = op.get_bind().scalar(
        sa.select(sa.literal(True))
        .select_from(PG_ROLES)
        .where(PG_ROLES.c.rolname == "wcrs_monitor")
    )
    return bool(exists)


def upgrade() -> None:
    """Grant SELECT on monitoring tables when wcrs_monitor exists in the cluster."""
    if _monitor_role_exists():
        op.execute(MONITOR_SELECT.to_sql())


def downgrade() -> None:
    """Revoke monitor SELECT grants when wcrs_monitor exists in the cluster."""
    if _monitor_role_exists():
        op.execute(MONITOR_SELECT.invert().to_sql())
