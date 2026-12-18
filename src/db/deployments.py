"""Selection of the active risk model."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncConnection

from src.db.models import Model, ModelDeployment, ModelVersion


@dataclass(frozen=True)
class ActiveDeploymentRecord:
    """Active model deployment joined with its model version and model UUID."""

    deployment_id: int
    deployment_uuid: UUID
    deployed_at: datetime
    model_uuid: UUID
    version: ModelVersion


async def get_active_deployment(
    connection: AsyncConnection,
) -> ActiveDeploymentRecord | None:
    """Return the active deployment ordered by deployment time and ID, if any."""
    deployments = ModelDeployment.__table__
    versions = ModelVersion.__table__
    models = Model.__table__
    query = (
        select(
            deployments.c.id.label("deployment_id"),
            deployments.c.uuid.label("deployment_uuid"),
            deployments.c.deployed_at.label("deployed_at"),
            models.c.uuid.label("model_uuid"),
            versions,
        )
        .join_from(deployments, versions, deployments.c.model_version_id == versions.c.id)
        .join(models, versions.c.model_id == models.c.id)
        .order_by(deployments.c.deployed_at.desc(), deployments.c.id.desc())
        .limit(1)
    )
    row = (await connection.execute(query)).mappings().one_or_none()
    if row is None:
        return None
    data = dict(row)
    deployment_id = data.pop("deployment_id")
    deployment_uuid = data.pop("deployment_uuid")
    deployed_at = data.pop("deployed_at")
    model_uuid = data.pop("model_uuid")
    return ActiveDeploymentRecord(
        deployment_id=deployment_id,
        deployment_uuid=deployment_uuid,
        deployed_at=deployed_at,
        model_uuid=model_uuid,
        version=ModelVersion(**data),
    )


async def active_deployment(connection: AsyncConnection) -> tuple[int, ModelVersion]:
    """Return the active deployment ID and its version for live scoring."""
    record = await get_active_deployment(connection)
    if record is None:
        raise NoResultFound("No active model deployment found.")
    return record.deployment_id, record.version
