"""NumPy PSI and SciPy two-sample Kolmogorov-Smirnov drift calculations."""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

import numpy as np
from numpy.typing import NDArray
from scipy.stats import ks_2samp

DEFAULT_PSI_WARNING_THRESHOLD = 0.10
DEFAULT_PSI_HIGH_THRESHOLD = 0.25


class PsiDriftSeverity(StrEnum):
    """Categorical PSI drift severity levels."""

    NONE = "none"
    WARNING = "warning"
    HIGH = "high"


@dataclass(frozen=True)
class KsTestResult:
    """Two-sample Kolmogorov-Smirnov test output."""

    statistic: float
    pvalue: float


def _validate_finite_non_empty(values: NDArray[np.float64], *, name: str) -> NDArray[np.float64]:
    """Validate a 1D float64 array is non-empty and contains only finite values."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError(f"{name} must be a non-empty 1D array")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} must contain only finite values")
    return arr


def _open_outer_edges(bin_edges: Sequence[float]) -> NDArray[np.float64]:
    """Validate bin_edges and open outer bins to (-inf, +inf) for out-of-range values."""
    if len(bin_edges) < 2:
        raise ValueError("bin_edges must contain at least 2 boundaries")
    edges = np.asarray(bin_edges, dtype=np.float64)
    if not np.all(np.isfinite(edges)):
        raise ValueError("bin_edges must be finite")
    if np.any(np.diff(edges) <= 0.0):
        raise ValueError("bin_edges must be strictly increasing")
    if len(edges) == 2:
        return np.array([-np.inf, np.inf], dtype=np.float64)
    return np.concatenate(([-np.inf], edges[1:-1], [np.inf]))


def _smooth_proportions(proportions: NDArray[np.float64], epsilon: float) -> NDArray[np.float64]:
    """Apply consistent empty-bin floor smoothing and renormalize to sum to 1."""
    if not math.isfinite(epsilon) or epsilon <= 0.0:
        raise ValueError("epsilon must be finite and positive")
    smoothed = np.maximum(proportions, epsilon)
    return smoothed / smoothed.sum()


def build_feature_histogram(
    values: NDArray[np.float64],
    *,
    num_bins: int = 10,
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """Build fixed quantile bin edges and reference proportions from observations."""
    if num_bins < 1:
        raise ValueError("num_bins must be at least 1")
    arr = _validate_finite_non_empty(values, name="values")
    raw_edges = np.quantile(arr, np.linspace(0.0, 1.0, num_bins + 1))
    unique_edges = np.unique(raw_edges)
    if unique_edges.size < 2:
        center = float(arr[0])
        bin_edges = (center - 1.0, center + 1.0)
        return bin_edges, (1.0,)

    bin_edges = tuple(float(edge) for edge in unique_edges)
    counts, _ = np.histogram(arr, bins=_open_outer_edges(bin_edges))
    proportions = counts.astype(np.float64) / float(arr.size)
    return bin_edges, tuple(float(p) for p in proportions)


def compute_psi(
    reference_proportions: Sequence[float],
    bin_edges: Sequence[float],
    live_values: NDArray[np.float64],
    *,
    epsilon: float = 1e-4,
) -> float:
    """Compute Population Stability Index using fixed reference bins and epsilon smoothing."""
    effective_edges = _open_outer_edges(bin_edges)
    ref_arr = np.asarray(reference_proportions, dtype=np.float64)
    if ref_arr.ndim != 1 or ref_arr.size != len(bin_edges) - 1:
        raise ValueError("reference_proportions length must equal len(bin_edges) - 1")
    if not np.all(np.isfinite(ref_arr)) or np.any(ref_arr < 0.0):
        raise ValueError("reference_proportions must be finite and non-negative")
    if not math.isclose(float(ref_arr.sum()), 1.0, rel_tol=1e-6, abs_tol=1e-6):
        raise ValueError("reference_proportions must sum to 1.0")

    live_arr = _validate_finite_non_empty(live_values, name="live_values")
    live_counts, _ = np.histogram(live_arr, bins=effective_edges)
    live_props = live_counts.astype(np.float64) / float(live_arr.size)

    expected = _smooth_proportions(ref_arr, epsilon)
    actual = _smooth_proportions(live_props, epsilon)
    psi = float(np.sum((actual - expected) * np.log(actual / expected)))
    return max(0.0, psi)


def compute_ks(
    reference_sorted_values: NDArray[np.float64],
    live_values: NDArray[np.float64],
) -> KsTestResult:
    """Compute two-sample Kolmogorov-Smirnov statistic and p-value."""
    ref_arr = _validate_finite_non_empty(
        reference_sorted_values, name="reference_sorted_values"
    )
    live_arr = _validate_finite_non_empty(live_values, name="live_values")
    result = ks_2samp(ref_arr, live_arr, alternative="two-sided", method="auto")
    return KsTestResult(statistic=float(result.statistic), pvalue=float(result.pvalue))


def classify_psi_drift(
    psi: float,
    *,
    warning_threshold: float = DEFAULT_PSI_WARNING_THRESHOLD,
    high_threshold: float = DEFAULT_PSI_HIGH_THRESHOLD,
) -> PsiDriftSeverity:
    """Classify a finite PSI value into 'none', 'warning', or 'high'."""
    if not math.isfinite(psi) or psi < 0.0:
        raise ValueError("psi must be finite and non-negative")
    if not math.isfinite(warning_threshold) or warning_threshold <= 0.0:
        raise ValueError("warning_threshold must be finite and positive")
    if not math.isfinite(high_threshold) or high_threshold <= warning_threshold:
        raise ValueError("high_threshold must be greater than warning_threshold")
    if psi >= high_threshold:
        return PsiDriftSeverity.HIGH
    if psi >= warning_threshold:
        return PsiDriftSeverity.WARNING
    return PsiDriftSeverity.NONE


def compute_drifted_feature_share(
    feature_psi: Mapping[str, float],
    *,
    expected_features: Sequence[str],
    warning_threshold: float = DEFAULT_PSI_WARNING_THRESHOLD,
) -> float | None:
    """Compute fraction of expected features with PSI >= warning_threshold, or None if incomplete."""
    if not expected_features:
        raise ValueError("expected_features must be non-empty")
    if not math.isfinite(warning_threshold) or warning_threshold <= 0.0:
        raise ValueError("warning_threshold must be finite and positive")
    if any(name not in feature_psi for name in expected_features):
        return None
    flagged = 0
    for name in expected_features:
        psi = feature_psi[name]
        if not math.isfinite(psi) or psi < 0.0:
            return None
        if psi >= warning_threshold:
            flagged += 1
    return float(flagged) / float(len(expected_features))
