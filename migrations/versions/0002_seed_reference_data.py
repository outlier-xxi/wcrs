"""Load the initial classifications and deploy the heuristic."""

import hashlib
import json

import sqlalchemy as sa
from alembic import op

from migrations.seed_data.initial import MODEL, REGIONS, SECTORS, VERSION

revision = "0002"
down_revision = "0001"


def reference_tables() -> sa.MetaData:
    """Reflect the schema at this revision independently of application code."""
    metadata = sa.MetaData()
    metadata.reflect(
        bind=op.get_bind(),
        only=["regions", "sectors", "models", "model_versions", "model_deployments"],
    )
    return metadata


def upgrade() -> None:
    """Register one immutable model version and its initial deployment."""
    tables = reference_tables().tables
    connection = op.get_bind()
    connection.execute(tables["regions"].insert(), REGIONS)
    connection.execute(tables["sectors"].insert(), SECTORS)
    models = tables["models"]
    versions = tables["model_versions"]
    model_id = connection.scalar(models.insert().values(**MODEL).returning(models.c.id))
    params = json.dumps(VERSION["params"], sort_keys=True, separators=(",", ":"))
    version_id = connection.scalar(
        versions.insert()
        .values(
            **VERSION,
            model_id=model_id,
            artifact_hash=hashlib.sha256(params.encode()).digest(),
        )
        .returning(versions.c.id)
    )
    connection.execute(
        tables["model_deployments"].insert().values(model_version_id=version_id)
    )


def downgrade() -> None:
    """Remove unused seed data. Foreign keys protect any dependent history."""
    tables = reference_tables().tables
    connection = op.get_bind()
    versions = tables["model_versions"]
    deployments = tables["model_deployments"]
    models = tables["models"]
    regions = tables["regions"]
    sectors = tables["sectors"]
    version_id, model_id = connection.execute(
        sa.select(versions.c.id, versions.c.model_id).where(
            versions.c.version == VERSION["version"]
        )
    ).one()
    first_deployment = (
        sa.select(deployments.c.id)
        .where(deployments.c.model_version_id == version_id)
        .order_by(deployments.c.id)
        .limit(1)
        .scalar_subquery()
    )
    connection.execute(deployments.delete().where(deployments.c.id == first_deployment))
    connection.execute(versions.delete().where(versions.c.id == version_id))
    connection.execute(models.delete().where(models.c.id == model_id))
    codes = [row["ine_community_code"] for row in REGIONS]
    connection.execute(regions.delete().where(regions.c.ine_community_code.in_(codes)))
    connection.execute(
        sectors.delete().where(
            sectors.c.nace_code.in_([row["nace_code"] for row in SECTORS])
        )
    )
