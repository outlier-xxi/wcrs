"""SQLAlchemy Core live-window queries and feature drift evaluation."""

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from src.common.log import logger
from src.db.models import (
    CompanyDetails,
    ModelDeployment,
    ScoringResult,
    ScoringSubmission,
)
from src.monitoring.features import (
    FEATURE_DEFINITIONS,
    FeatureObservation,
    extract_feature_values,
)
from src.monitoring.profiles import ProfileError, ProfileStore, ValidatedProfile
from src.monitoring.readiness import ReadinessSnapshot
from src.monitoring.stats import (
    DEFAULT_PSI_WARNING_THRESHOLD,
    compute_drifted_feature_share,
    compute_ks,
    compute_psi,
)


@dataclass(frozen=True)
class FeatureDriftMetric:
    """Computed PSI and two-sample KS metrics for one deployment and feature."""

    deployment_id: UUID
    model_version: UUID
    dataset_version: str
    feature: str
    psi: float
    ks_statistic: float
    ks_pvalue: float


@dataclass(frozen=True)
class DriftedFeatureShareMetric:
    """Share of evaluated features at or above the PSI warning threshold."""

    deployment_id: UUID
    model_version: UUID
    dataset_version: str
    share: float


@dataclass(frozen=True)
class DriftSnapshot:
    """Combined readiness and feature drift evaluation for one monitor cycle."""

    readiness: ReadinessSnapshot
    feature_metrics: tuple[FeatureDriftMetric, ...] = ()
    drifted_feature_shares: tuple[DriftedFeatureShareMetric, ...] = ()


async def _fetch_ready_observations(
    connection: AsyncConnection,
    *,
    snapshot: ReadinessSnapshot,
    deployment_ids: list[UUID],
) -> dict[UUID, list[FeatureObservation]]:
    """Fetch one observation per successful live submission joined to its exact snapshot."""
    results = ScoringResult.__table__
    deployments = ModelDeployment.__table__
    submissions = ScoringSubmission.__table__
    details = CompanyDetails.__table__

    query = (
        sa.select(
            deployments.c.uuid.label("deployment_id"),
            results.c.scoring_submission_id.label("submission_id"),
            submissions.c.requested_amount.label("requested_amount"),
            details.c.employees.label("employees"),
            details.c.annual_revenue.label("annual_revenue"),
        )
        .select_from(
            results.join(
                deployments, results.c.model_deployment_id == deployments.c.id
            )
            .join(submissions, results.c.scoring_submission_id == submissions.c.id)
            .join(details, submissions.c.company_details_id == details.c.id)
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
    by_deployment: dict[UUID, dict[int, FeatureObservation]] = {
        dep_id: {} for dep_id in deployment_ids
    }
    for row in rows:
        dep_id = row["deployment_id"]
        sub_id = int(row["submission_id"])
        if sub_id not in by_deployment[dep_id]:
            by_deployment[dep_id][sub_id] = FeatureObservation(
                requested_amount=row["requested_amount"],
                employees=row["employees"],
                annual_revenue=row["annual_revenue"],
            )
    return {
        dep_id: list(obs_by_sub.values()) for dep_id, obs_by_sub in by_deployment.items()
    }


async def evaluate_window_drift(
    connection: AsyncConnection,
    *,
    snapshot: ReadinessSnapshot,
    profile_store: ProfileStore,
    psi_warning_threshold: float = DEFAULT_PSI_WARNING_THRESHOLD,
) -> DriftSnapshot:
    """Resolve deployment baselines and compute feature drift for ready windows."""
    profiles_by_deployment: dict[UUID, ValidatedProfile] = {}
    for deployment in snapshot.deployments:
        if not deployment.training_dataset_version:
            raise ProfileError(
                f"Deployment {deployment.deployment_id} is missing training_dataset_version"
            )
        profiles_by_deployment[deployment.deployment_id] = profile_store.get(
            deployment.training_dataset_version
        )

    ready_deployments = [d for d in snapshot.deployments if d.is_ready]
    if not ready_deployments:
        return DriftSnapshot(
            readiness=snapshot,
            feature_metrics=(),
            drifted_feature_shares=(),
        )

    observations_by_deployment = await _fetch_ready_observations(
        connection,
        snapshot=snapshot,
        deployment_ids=[d.deployment_id for d in ready_deployments],
    )

    expected_features = tuple(FEATURE_DEFINITIONS)
    metrics: list[FeatureDriftMetric] = []
    shares: list[DriftedFeatureShareMetric] = []
    for deployment in ready_deployments:
        observations = observations_by_deployment.get(deployment.deployment_id, [])
        if not observations:
            raise ValueError(
                f"Ready deployment {deployment.deployment_id} returned no live observations"
            )
        validated = profiles_by_deployment[deployment.deployment_id]
        psi_by_feature: dict[str, float] = {}
        for feature_name in expected_features:
            feat_profile = validated.profile.features.get(feature_name)
            sorted_ref = validated.sorted_arrays.get(feature_name)
            if feat_profile is None or sorted_ref is None:
                raise ProfileError(
                    f"Reference profile {validated.profile.dataset_version!r} missing feature {feature_name!r}"
                )
            try:
                live_values = extract_feature_values(observations, feature_name)
                psi = compute_psi(
                    feat_profile.reference_proportions,
                    feat_profile.bin_edges,
                    live_values,
                    epsilon=validated.profile.psi_epsilon,
                )
                ks = compute_ks(sorted_ref, live_values)
            except (ValueError, ArithmeticError) as exc:
                logger.warning(
                    "feature_drift_evaluation_failed",
                    deployment_id=str(deployment.deployment_id),
                    model_version=str(deployment.model_version),
                    dataset_version=validated.profile.dataset_version,
                    feature=feature_name,
                    error_type=type(exc).__name__,
                )
                continue

            psi_by_feature[feature_name] = psi
            metrics.append(
                FeatureDriftMetric(
                    deployment_id=deployment.deployment_id,
                    model_version=deployment.model_version,
                    dataset_version=validated.profile.dataset_version,
                    feature=feature_name,
                    psi=psi,
                    ks_statistic=ks.statistic,
                    ks_pvalue=ks.pvalue,
                )
            )

        share = compute_drifted_feature_share(
            psi_by_feature,
            expected_features=expected_features,
            warning_threshold=psi_warning_threshold,
        )
        if share is not None:
            shares.append(
                DriftedFeatureShareMetric(
                    deployment_id=deployment.deployment_id,
                    model_version=deployment.model_version,
                    dataset_version=validated.profile.dataset_version,
                    share=share,
                )
            )

    return DriftSnapshot(
        readiness=snapshot,
        feature_metrics=tuple(metrics),
        drifted_feature_shares=tuple(shares),
    )
