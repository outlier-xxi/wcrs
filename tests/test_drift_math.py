"""Unit tests for shared feature extraction and NumPy/SciPy drift statistics."""

import math
from decimal import Decimal

import numpy as np
import pytest

from src.monitoring.features import (
    FEATURE_DEFINITIONS,
    FeatureObservation,
    extract_feature_values,
)
from src.monitoring.stats import build_feature_histogram, compute_ks, compute_psi


def test_extract_requested_amount_matches_offline_and_online_inputs() -> None:
    """Apply the identical requested_amount transformation to offline and DB inputs."""
    assert "requested_amount" in FEATURE_DEFINITIONS
    rows = [
        FeatureObservation(requested_amount=12964.83),
        FeatureObservation(requested_amount=Decimal("334548.78")),
    ]
    values = extract_feature_values(rows, "requested_amount")
    assert values.dtype == np.float64
    assert values.tolist() == pytest.approx([12964.83, 334548.78])

    with pytest.raises(ValueError, match="positive"):
        extract_feature_values([FeatureObservation(requested_amount=0.0)], "requested_amount")
    with pytest.raises(ValueError, match="finite"):
        extract_feature_values([FeatureObservation(requested_amount=math.nan)], "requested_amount")
    with pytest.raises(ValueError, match="Unknown feature"):
        extract_feature_values(rows, "nonexistent_feature")


def test_psi_matches_independent_calculation_and_handles_identical_and_empty_bins() -> None:
    """Compute exact PSI for known proportions, zero for identical, and finite for empty bins."""
    # Hand-verified 2-bin example: ref=[0.5, 0.5], live=[0.8, 0.2] (both > epsilon).
    bin_edges = (0.0, 10.0, 20.0)
    ref_props = (0.5, 0.5)
    live_vals = np.array([1.0] * 8 + [15.0] * 2, dtype=np.float64)
    expected_psi = (0.8 - 0.5) * math.log(0.8 / 0.5) + (0.2 - 0.5) * math.log(0.2 / 0.5)
    assert compute_psi(ref_props, bin_edges, live_vals, epsilon=1e-4) == pytest.approx(
        expected_psi, rel=1e-9
    )

    # Identical proportions yield PSI == 0.0.
    identical_vals = np.array([2.0, 12.0], dtype=np.float64)
    assert compute_psi(ref_props, bin_edges, identical_vals, epsilon=1e-4) == pytest.approx(
        0.0, abs=1e-12
    )

    # Empty bin in live (all 10 observations in upper bin) -> smoothed cleanly with epsilon.
    all_upper = np.array([15.0] * 10, dtype=np.float64)
    eps = 1e-4
    # Smoothed & renormalized distributions:
    # ref: [0.5, 0.5] -> sum=1.0
    # actual: [eps, 1.0] / (1.0 + eps)
    a0 = eps / (1.0 + eps)
    a1 = 1.0 / (1.0 + eps)
    expected_empty_psi = (a0 - 0.5) * math.log(a0 / 0.5) + (a1 - 0.5) * math.log(a1 / 0.5)
    psi_empty = compute_psi(ref_props, bin_edges, all_upper, epsilon=eps)
    assert math.isfinite(psi_empty)
    assert psi_empty == pytest.approx(expected_empty_psi, rel=1e-9)


def test_psi_places_out_of_range_values_into_outer_bins() -> None:
    """Route live values below min and above max reference edges into open outer bins."""
    ref_vals = np.linspace(100.0, 1000.0, 100, dtype=np.float64)
    bin_edges, ref_props = build_feature_histogram(ref_vals, num_bins=10)
    assert len(bin_edges) == 11
    assert len(ref_props) == 10
    assert sum(ref_props) == pytest.approx(1.0)

    # Below bin_edges[0] and above bin_edges[-1] must land in outer bins without dropping samples.
    out_of_range = np.array([1.0, 5.0, 10_000.0, 50_000.0], dtype=np.float64)
    psi = compute_psi(ref_props, bin_edges, out_of_range, epsilon=1e-4)
    assert math.isfinite(psi)
    assert psi > 0.25

    # Compare against explicitly putting 2 in lowest bin and 2 in highest bin -> must match.
    in_outer_bins = np.array(
        [bin_edges[0] + 1.0, bin_edges[0] + 2.0, bin_edges[-1] - 2.0, bin_edges[-1] - 1.0],
        dtype=np.float64,
    )
    assert psi == pytest.approx(
        compute_psi(ref_props, bin_edges, in_outer_bins, epsilon=1e-4), rel=1e-12
    )


def test_ks_two_sample_detects_identical_and_shifted_distributions() -> None:
    """Compute exact zero KS for identical arrays and large statistic/tiny p-value for shifted."""
    ref_sorted = np.sort(np.linspace(1000.0, 50000.0, 139, dtype=np.float64))

    ks_identical = compute_ks(ref_sorted, ref_sorted.copy())
    assert ks_identical.statistic == pytest.approx(0.0, abs=1e-12)
    assert ks_identical.pvalue == pytest.approx(1.0, abs=1e-12)

    shifted = ref_sorted * 2.5
    ks_shifted = compute_ks(ref_sorted, shifted)
    assert ks_shifted.statistic > 0.5
    assert ks_shifted.pvalue < 1e-6


def test_psi_and_ks_reject_invalid_inputs() -> None:
    """Reject empty arrays, non-finite observations, and malformed histogram inputs."""
    with pytest.raises(ValueError, match="non-empty"):
        compute_psi((0.5, 0.5), (0.0, 10.0, 20.0), np.array([], dtype=np.float64), epsilon=1e-4)
    with pytest.raises(ValueError, match="finite"):
        compute_psi((0.5, 0.5), (0.0, 10.0, 20.0), np.array([1.0, np.nan]), epsilon=1e-4)
    with pytest.raises(ValueError, match="bin_edges"):
        compute_psi((0.5, 0.5), (0.0, 10.0), np.array([1.0]), epsilon=1e-4)
    with pytest.raises(ValueError, match="non-empty"):
        compute_ks(np.array([1.0, 2.0]), np.array([], dtype=np.float64))
    with pytest.raises(ValueError, match="finite"):
        compute_ks(np.array([1.0, 2.0]), np.array([1.0, np.inf]))
