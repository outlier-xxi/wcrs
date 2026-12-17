"""Selection of the active risk model."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from src.db.models import ModelDeployment, ModelVersion


async def active_deployment(connection: AsyncConnection) -> tuple[int, ModelVersion]:
    """Return the active deployment ID and its version for live scoring."""
    deployments = ModelDeployment.__table__
    versions = ModelVersion.__table__
    query = (
        select(deployments.c.id.label("deployment_id"), versions)
        .join_from(deployments, versions)
        .order_by(deployments.c.deployed_at.desc(), deployments.c.id.desc())
        .limit(1)
    )
    row = dict((await connection.execute(query)).mappings().one())
    deployment_id = row.pop("deployment_id")
    return deployment_id, ModelVersion(**row)
