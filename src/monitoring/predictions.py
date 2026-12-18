"""SQLAlchemy Core live prediction high-risk share and baseline comparison."""

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from src.db.models import ModelDeployment, ScoringResult
from src.monitoring.baselines import BaselineStore
from src.monitoring.readiness import ReadinessSnapshot


@dataclass(frozen=True)
class PredictionDriftMetric:
    """Live vs offline-baseline high-risk model prediction share for one ready deployment."""

    deployment_id: UUID
    model_version: UUID
    dataset_version: str
    observation_count: int
    high_risk_count: int
    live_high_risk_share: float
    baseline_available: bool
    baseline_high_risk_share: float | None = None
    high_risk_share_change_pp: float | None = None


async def _fetch_ready_prediction_counts(
    connection: AsyncConnection,
    *,
    snapshot: ReadinessSnapshot,
    deployment_ids: list[UUID],
) -> dict[UUID, tuple[int, int]]:
    """Return (total_count, high_risk_count) deduplicated by submission for ready deployments."""
    results = ScoringResult.__table__
    deployments = ModelDeployment.__table__

    query = (
        sa.select(
            deployments.c.uuid.label("deployment_id"),
            results.c.scoring_submission_id.label("submission_id"),
            results.c.risk_label.label("risk_label"),
        )
        .select_from(
            results.join(
                deployments, results.c.model_deployment_id == deployments.c.id
            )
        )
        .where(
            deployments.c.uuid.in_(deployment_ids),
            results.c.execution_mode == "live",
            results.c.status == "success",
            results.c.created_at >= snapshot.window_start,
            results.c.created_at <= snapshot.evaluated_at,
        )
        .order_by(deployments.c.id.asc(), results.c.scoring_submission_id.asc())
    )

    rows = (await connection.execute(query)).mappings().all()
    by_deployment: dict[UUID, dict[int, str]] = {dep_id: {} for dep_id in deployment_ids}
    for row in rows:
        dep_id = row["deployment_id"]
        sub_id = int(row["submission_id"])
        if sub_id not in by_deployment[dep_id]:
            by_deployment[dep_id][sub_id] = str(row["risk_label"])

    counts: dict[UUID, tuple[int, int]] = {}
    for dep_id, labels_by_sub in by_deployment.items():
        total = len(labels_by_sub)
        high_risk = sum(1 for label in labels_by_sub.values() if label == "high_risk")
        counts[dep_id] = (total, high_risk)
    return counts


async def evaluate_prediction_drift(
    connection: AsyncConnection,
    *,
    snapshot: ReadinessSnapshot,
    baseline_store: BaselineStore,
) -> tuple[PredictionDriftMetric, ...]:
    """Compute live high-risk prediction share and baseline pp change for ready windows."""
    ready_deployments = [d for d in snapshot.deployments if d.is_ready]
    if not ready_deployments:
        return ()

    counts_by_deployment = await _fetch_ready_prediction_counts(
        connection,
        snapshot=snapshot,
        deployment_ids=[d.deployment_id for d in ready_deployments],
    )

    metrics: list[PredictionDriftMetric] = []
    for deployment in ready_deployments:
        total_count, high_risk_count = counts_by_deployment.get(
            deployment.deployment_id, (0, 0)
        )
        if total_count <= 0:
            raise ValueError(
                f"Ready deployment {deployment.deployment_id} returned no live predictions"
            )
        live_share = high_risk_count / total_count
        dataset_version = deployment.training_dataset_version or "unknown"
        baseline = baseline_store.get(
            deployment.training_dataset_version,
            deployment.model_version,
        )
        if baseline is None:
            metrics.append(
                PredictionDriftMetric(
                    deployment_id=deployment.deployment_id,
                    model_version=deployment.model_version,
                    dataset_version=dataset_version,
                    observation_count=total_count,
                    high_risk_count=high_risk_count,
                    live_high_risk_share=live_share,
                    baseline_available=False,
                )
            )
        else:
            change_pp = (live_share - baseline.high_risk_share) * 100.0
            metrics.append(
                PredictionDriftMetric(
                    deployment_id=deployment.deployment_id,
                    model_version=deployment.model_version,
                    dataset_version=baseline.dataset_version,
                    observation_count=total_count,
                    high_risk_count=high_risk_count,
                    live_high_risk_share=live_share,
                    baseline_available=True,
                    baseline_high_risk_share=baseline.high_risk_share,
                    high_risk_share_change_pp=change_pp,
                )
            )

    return tuple(metrics)
