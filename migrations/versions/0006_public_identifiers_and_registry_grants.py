"""Add public UUIDv7 identifiers and registry privileges."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy_declarative_extensions.dialects.postgresql import Grant

revision = "0006"
down_revision = "0005"

PUBLIC_UUID_TABLES = (
    ("companies", "Public company UUIDv7.", "company_uuidv7"),
    ("company_details", "Public snapshot UUIDv7.", "snapshot_uuidv7"),
    ("models", "Public model UUIDv7.", "model_uuidv7"),
    ("model_deployments", "Public deployment UUIDv7.", "deployment_uuidv7"),
)
MODEL_NAME_UNIQUE = "models_name_key"
MODELS = sa.table("models", sa.column("name", pg.TEXT()))
REGISTRY_INSERT = Grant.new("INSERT", to="wcrs_app").on_tables(
    "public.models",
    "public.model_versions",
    "public.model_deployments",
)


def upgrade() -> None:
    """Backfill public UUIDv7s, enforce unique model names, and extend registry grants.

    Raises:
        RuntimeError: Duplicate model names exist in ``models``.
    """
    duplicate_names = (
        sa.select(MODELS.c.name)
        .group_by(MODELS.c.name)
        .having(sa.func.count() > 1)
        .order_by(MODELS.c.name)
    )
    duplicates = op.get_bind().scalars(duplicate_names).all()
    if duplicates:
        joined = ", ".join(repr(name) for name in duplicates)
        raise RuntimeError(
            "Cannot enforce unique model names while duplicate models.name rows exist: "
            f"{joined}. Deduplicate or rename conflicting models before retrying."
        )
    op.create_unique_constraint(MODEL_NAME_UNIQUE, "models", ["name"])
    for table_name, comment, check_name in PUBLIC_UUID_TABLES:
        op.add_column(table_name, sa.Column("uuid", pg.UUID(), nullable=True, comment=comment))
        table = sa.table(table_name, sa.column("uuid", pg.UUID()))
        op.execute(sa.update(table).values(uuid=sa.func.uuidv7()))
        op.alter_column(table_name, "uuid", nullable=False, server_default=sa.func.uuidv7())
        op.create_unique_constraint(f"{table_name}_uuid_key", table_name, ["uuid"])
        op.create_check_constraint(
            check_name,
            table_name,
            sa.func.uuid_extract_version(sa.column("uuid")).is_not_distinct_from(7),
        )
    op.execute(REGISTRY_INSERT.to_sql())


def downgrade() -> None:
    """Remove registry insert grants, public UUIDv7 columns, and model name uniqueness."""
    op.execute(REGISTRY_INSERT.invert().to_sql())
    for table_name, _, check_name in reversed(PUBLIC_UUID_TABLES):
        op.drop_constraint(check_name, table_name, type_="check")
        op.drop_constraint(f"{table_name}_uuid_key", table_name, type_="unique")
        op.drop_column(table_name, "uuid")
    op.drop_constraint(MODEL_NAME_UNIQUE, "models", type_="unique")
