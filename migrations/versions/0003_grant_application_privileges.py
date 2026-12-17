"""Allow the application role to read the registry and append history."""

from alembic import op
from sqlalchemy_declarative_extensions.dialects.postgresql import Grant

revision = "0003"
down_revision = "0002"

PRIVILEGES = (
    Grant.new("SELECT", to="wcrs_app").on_tables(
        "public.regions",
        "public.sectors",
        "public.models",
        "public.model_versions",
        "public.model_deployments",
    ),
    Grant.new("SELECT", "INSERT", "UPDATE", to="wcrs_app").on_tables(
        "public.companies"
    ),
    Grant.new("SELECT", "INSERT", to="wcrs_app").on_tables(
        "public.company_details", "public.applications", "public.scoring_results"
    ),
)


def upgrade() -> None:
    """Apply the application role's per-table privileges."""
    for grant in PRIVILEGES:
        op.execute(grant.to_sql())


def downgrade() -> None:
    """Revoke the table privileges managed by this revision."""
    for grant in PRIVILEGES:
        op.execute(grant.invert().to_sql())
