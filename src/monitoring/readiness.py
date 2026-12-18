"""SQLAlchemy Core queries for deployment window observation counts and readiness."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from src.db.deployments import get_active_deployment
from src.db.models import ModelDeployment, ModelVersion, ScoringResult


class ReadinessState(StrEnum):
    """Observation accumulation state for a deployment lookback window."""

    EMPTY = "empty"
    COLLECTING = "collecting"
    READY = "ready"


@dataclass(frozen=True)
class DeploymentReadiness:
    """Observation count and readiness status for one model deployment."""

    deployment_id: UUID
    model_version: UUID
    observation_count: int
    min_samples: int
    state: ReadinessState
    is_ready: bool
    is_active: bool
    training_dataset_version: str | None = None


@dataclass(frozen=True)
class ReadinessSnapshot:
    """Point-in-time readiness evaluation across active and in-window deployments."""

    evaluated_at: datetime
    window_start: datetime
    min_samples: int
    deployments: tuple[DeploymentReadiness, ...]


def classify_readiness(observation_count: int, min_samples: int) -> ReadinessState:
    """Classify an observation count into empty, collecting, or ready."""
    if observation_count <= 0:
        return ReadinessState.EMPTY
    if observation_count < min_samples:
        return ReadinessState.COLLECTING
    return ReadinessState.READY


async def evaluate_window_readiness(
    connection: AsyncConnection,
    *,
    window: timedelta,
    min_samples: int,
    evaluated_at: datetime | None = None,
) -> ReadinessSnapshot:
    """Count successful live submissions per deployment in the lookback window."""
    if min_samples < 1:
        raise ValueError("min_samples must be at least 1")
    if window <= timedelta(0):
        raise ValueError("window must be positive")

    resolved_evaluated_at = evaluated_at
    if resolved_evaluated_at is None:
        resolved_evaluated_at = await connection.scalar(sa.select(sa.func.now()))
        assert resolved_evaluated_at is not None

    window_start = resolved_evaluated_at - window
    active_record = await get_active_deployment(connection)
    active_deployment_uuid = (
        active_record.deployment_uuid if active_record is not None else None
    )

    results = ScoringResult.__table__
    deployments = ModelDeployment.__table__
    versions = ModelVersion.__table__

    counts_query = (
        sa.select(
            deployments.c.uuid.label("deployment_id"),
            versions.c.version.label("model_version"),
            versions.c.training_dataset_version.label("training_dataset_version"),
            sa.func.count(sa.distinct(results.c.scoring_submission_id)).label(
                "observation_count"
            ),
        )
        .select_from(
            results.join(
                deployments, results.c.model_deployment_id == deployments.c.id
            ).join(versions, deployments.c.model_version_id == versions.c.id)
        )
        .where(
            results.c.execution_mode == "live",
            results.c.status == "success",
            results.c.created_at >= window_start,
            results.c.created_at <= resolved_evaluated_at,
        )
        .group_by(
            deployments.c.id,
            deployments.c.uuid,
            deployments.c.deployed_at,
            versions.c.version,
            versions.c.training_dataset_version,
        )
        .order_by(deployments.c.deployed_at.desc(), deployments.c.id.desc())
    )

    rows = (await connection.execute(counts_query)).mappings().all()
    items: list[DeploymentReadiness] = []
    seen_deployments: set[UUID] = set()

    for row in rows:
        deployment_id = row["deployment_id"]
        observation_count = int(row["observation_count"])
        state = classify_readiness(observation_count, min_samples)
        items.append(
            DeploymentReadiness(
                deployment_id=deployment_id,
                model_version=row["model_version"],
                observation_count=observation_count,
                min_samples=min_samples,
                state=state,
                is_ready=state == ReadinessState.READY,
                is_active=deployment_id == active_deployment_uuid,
                training_dataset_version=row["training_dataset_version"],
            )
        )
        seen_deployments.add(deployment_id)

    # Always surface the current active deployment even before it receives live traffic.
    if active_record is not None and active_record.deployment_uuid not in seen_deployments:
        items.insert(
            0,
            DeploymentReadiness(
                deployment_id=active_record.deployment_uuid,
                model_version=active_record.version.version,
                observation_count=0,
                min_samples=min_samples,
                state=ReadinessState.EMPTY,
                is_ready=False,
                is_active=True,
                training_dataset_version=active_record.version.training_dataset_version,
            ),
        )

    return ReadinessSnapshot(
        evaluated_at=resolved_evaluated_at,
        window_start=window_start,
        min_samples=min_samples,
        deployments=tuple(items),
    )
