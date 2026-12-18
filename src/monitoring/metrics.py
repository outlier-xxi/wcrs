"""Isolated Prometheus metrics registry for the drift monitor service."""

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    generate_latest,
)

from src.monitoring.drift import DriftedFeatureShareMetric, FeatureDriftMetric
from src.monitoring.predictions import PredictionDriftMetric
from src.monitoring.readiness import ReadinessSnapshot, ReadinessState
from src.monitoring.stats import (
    DEFAULT_PSI_HIGH_THRESHOLD,
    DEFAULT_PSI_WARNING_THRESHOLD,
)

_ALL_STATES: tuple[ReadinessState, ...] = (
    ReadinessState.EMPTY,
    ReadinessState.COLLECTING,
    ReadinessState.READY,
)


class MonitorMetrics:
    """Cached drift-monitor metrics backed by an isolated CollectorRegistry."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.window_observations = Gauge(
            "wcrs_monitor_window_observations",
            "Qualifying successful live scoring submissions in the lookback window.",
            ("deployment_id", "model_version"),
            registry=self.registry,
        )
        self.window_ready = Gauge(
            "wcrs_monitor_window_ready",
            "Whether the deployment observation window meets the minimum sample count (1=ready, 0=not ready).",
            ("deployment_id", "model_version"),
            registry=self.registry,
        )
        self.window_state = Gauge(
            "wcrs_monitor_window_state",
            "Window readiness state per deployment (1 for active state, 0 otherwise).",
            ("deployment_id", "model_version", "state"),
            registry=self.registry,
        )
        self.deployment_active = Gauge(
            "wcrs_monitor_deployment_active",
            "Whether the deployment is the active model deployment (1=active, 0=inactive).",
            ("deployment_id", "model_version"),
            registry=self.registry,
        )
        self.evaluation_status = Gauge(
            "wcrs_monitor_evaluation_status",
            "Outcome of the latest monitor evaluation cycle (1=success, 0=failure).",
            registry=self.registry,
        )
        self.evaluations_total = Counter(
            "wcrs_monitor_evaluations_total",
            "Total monitor evaluation cycles by outcome status.",
            ("status",),
            registry=self.registry,
        )
        self.last_success_timestamp_seconds = Gauge(
            "wcrs_monitor_last_success_timestamp_seconds",
            "Unix timestamp in seconds of the last successful monitor evaluation.",
            registry=self.registry,
        )
        self.last_evaluation_duration_seconds = Gauge(
            "wcrs_monitor_last_evaluation_duration_seconds",
            "Duration in seconds of the most recent monitor evaluation cycle.",
            registry=self.registry,
        )
        self.min_samples = Gauge(
            "wcrs_monitor_min_samples",
            "Configured minimum successful live observations required for drift readiness.",
            registry=self.registry,
        )
        self.window_seconds = Gauge(
            "wcrs_monitor_window_seconds",
            "Configured lookback window duration in seconds.",
            registry=self.registry,
        )
        self.evaluation_interval_seconds = Gauge(
            "wcrs_monitor_evaluation_interval_seconds",
            "Configured monitor evaluation interval in seconds.",
            registry=self.registry,
        )
        self.psi_warning_threshold = Gauge(
            "wcrs_monitor_psi_warning_threshold",
            "Configured PSI warning threshold for feature drift.",
            registry=self.registry,
        )
        self.psi_high_threshold = Gauge(
            "wcrs_monitor_psi_high_threshold",
            "Configured PSI high-drift threshold for feature drift.",
            registry=self.registry,
        )
        self.feature_psi = Gauge(
            "wcrs_monitor_feature_psi",
            "Population Stability Index (PSI) for ready deployment windows.",
            ("deployment_id", "model_version", "dataset_version", "feature"),
            registry=self.registry,
        )
        self.feature_ks_statistic = Gauge(
            "wcrs_monitor_feature_ks_statistic",
            "Two-sample Kolmogorov-Smirnov statistic for ready deployment windows.",
            ("deployment_id", "model_version", "dataset_version", "feature"),
            registry=self.registry,
        )
        self.feature_ks_pvalue = Gauge(
            "wcrs_monitor_feature_ks_pvalue",
            "Two-sample Kolmogorov-Smirnov p-value for ready deployment windows.",
            ("deployment_id", "model_version", "dataset_version", "feature"),
            registry=self.registry,
        )
        self.drifted_features_share = Gauge(
            "wcrs_monitor_drifted_features_share",
            "Fraction of monitored features with PSI at or above the warning threshold for ready deployment windows.",
            ("deployment_id", "model_version", "dataset_version"),
            registry=self.registry,
        )
        self.prediction_high_risk_live_share = Gauge(
            "wcrs_monitor_prediction_high_risk_live_share",
            "Share of successful live model predictions labeled high_risk in ready deployment windows (independent of repayment outcomes).",
            ("deployment_id", "model_version", "dataset_version"),
            registry=self.registry,
        )
        self.prediction_baseline_available = Gauge(
            "wcrs_monitor_prediction_baseline_available",
            "Whether an offline model baseline high-risk share is available for the deployment model_version and dataset_version (1=available, 0=unavailable).",
            ("deployment_id", "model_version", "dataset_version"),
            registry=self.registry,
        )
        self.prediction_high_risk_baseline_share = Gauge(
            "wcrs_monitor_prediction_high_risk_baseline_share",
            "Offline reference-dataset high-risk share predicted by the deployment model_version (emitted only when baseline_available=1).",
            ("deployment_id", "model_version", "dataset_version"),
            registry=self.registry,
        )
        self.prediction_high_risk_share_change_pp = Gauge(
            "wcrs_monitor_prediction_high_risk_share_change_pp",
            "Signed percentage-point change in live high-risk model prediction share vs baseline ((live - baseline) * 100; emitted only when baseline_available=1).",
            ("deployment_id", "model_version", "dataset_version"),
            registry=self.registry,
        )

        self.evaluation_status.set(0.0)
        self.last_success_timestamp_seconds.set(0.0)

    def configure(
        self,
        *,
        min_samples: int,
        window_seconds: float,
        interval_seconds: float,
        psi_warning_threshold: float = DEFAULT_PSI_WARNING_THRESHOLD,
        psi_high_threshold: float = DEFAULT_PSI_HIGH_THRESHOLD,
    ) -> None:
        """Export configured monitor thresholds and schedule."""
        self.min_samples.set(min_samples)
        self.window_seconds.set(window_seconds)
        self.evaluation_interval_seconds.set(interval_seconds)
        self.psi_warning_threshold.set(psi_warning_threshold)
        self.psi_high_threshold.set(psi_high_threshold)

    def record_success(
        self,
        snapshot: ReadinessSnapshot,
        *,
        succeeded_at: float,
        duration_seconds: float,
        feature_metrics: tuple[FeatureDriftMetric, ...] = (),
        drifted_feature_shares: tuple[DriftedFeatureShareMetric, ...] = (),
        prediction_metrics: tuple[PredictionDriftMetric, ...] = (),
    ) -> None:
        """Replace cached deployment readiness and drift gauges and mark evaluation healthy."""
        self.window_observations.clear()
        self.window_ready.clear()
        self.window_state.clear()
        self.deployment_active.clear()
        self.feature_psi.clear()
        self.feature_ks_statistic.clear()
        self.feature_ks_pvalue.clear()
        self.drifted_features_share.clear()
        self.prediction_high_risk_live_share.clear()
        self.prediction_baseline_available.clear()
        self.prediction_high_risk_baseline_share.clear()
        self.prediction_high_risk_share_change_pp.clear()

        for item in snapshot.deployments:
            labels = {
                "deployment_id": str(item.deployment_id),
                "model_version": str(item.model_version),
            }
            self.window_observations.labels(**labels).set(item.observation_count)
            self.window_ready.labels(**labels).set(1.0 if item.is_ready else 0.0)
            self.deployment_active.labels(**labels).set(1.0 if item.is_active else 0.0)
            for candidate_state in _ALL_STATES:
                self.window_state.labels(**labels, state=candidate_state.value).set(
                    1.0 if item.state == candidate_state else 0.0
                )

        for metric in feature_metrics:
            drift_labels = {
                "deployment_id": str(metric.deployment_id),
                "model_version": str(metric.model_version),
                "dataset_version": metric.dataset_version,
                "feature": metric.feature,
            }
            self.feature_psi.labels(**drift_labels).set(metric.psi)
            self.feature_ks_statistic.labels(**drift_labels).set(metric.ks_statistic)
            self.feature_ks_pvalue.labels(**drift_labels).set(metric.ks_pvalue)

        for share_metric in drifted_feature_shares:
            share_labels = {
                "deployment_id": str(share_metric.deployment_id),
                "model_version": str(share_metric.model_version),
                "dataset_version": share_metric.dataset_version,
            }
            self.drifted_features_share.labels(**share_labels).set(share_metric.share)

        for pred in prediction_metrics:
            pred_labels = {
                "deployment_id": str(pred.deployment_id),
                "model_version": str(pred.model_version),
                "dataset_version": pred.dataset_version,
            }
            self.prediction_high_risk_live_share.labels(**pred_labels).set(
                pred.live_high_risk_share
            )
            self.prediction_baseline_available.labels(**pred_labels).set(
                1.0 if pred.baseline_available else 0.0
            )
            if (
                pred.baseline_available
                and pred.baseline_high_risk_share is not None
                and pred.high_risk_share_change_pp is not None
            ):
                self.prediction_high_risk_baseline_share.labels(**pred_labels).set(
                    pred.baseline_high_risk_share
                )
                self.prediction_high_risk_share_change_pp.labels(**pred_labels).set(
                    pred.high_risk_share_change_pp
                )

        self.evaluation_status.set(1.0)
        self.last_success_timestamp_seconds.set(succeeded_at)
        self.last_evaluation_duration_seconds.set(max(0.0, duration_seconds))
        self.evaluations_total.labels(status="success").inc()

    def record_failure(self, *, duration_seconds: float) -> None:
        """Mark the latest evaluation failed while preserving prior cached gauges."""
        self.evaluation_status.set(0.0)
        self.last_evaluation_duration_seconds.set(max(0.0, duration_seconds))
        self.evaluations_total.labels(status="error").inc()

    def render_latest(self) -> bytes:
        """Serialize cached metrics in Prometheus text exposition format."""
        return generate_latest(self.registry)


__all__ = ["CONTENT_TYPE_LATEST", "MonitorMetrics"]
