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
from src.monitoring.stats import (
    PsiDriftSeverity,
    build_feature_histogram,
    classify_psi_drift,
    compute_drifted_feature_share,
    compute_ks,
    compute_psi,
)


def test_extract_all_five_features_matches_offline_and_online_inputs() -> None:
    """Apply identical transformations across all five features and reject invalid inputs."""
    expected_features = (
        "requested_amount",
        "employees",
        "annual_revenue",
        "revenue_per_employee",
        "requested_to_revenue",
    )
    assert tuple(FEATURE_DEFINITIONS.keys()) == expected_features

    rows = [
        FeatureObservation(
            requested_amount=12964.83,
            employees=1,
            annual_revenue=162074.97,
        ),
        FeatureObservation(
            requested_amount=Decimal("334548.78"),
            employees=18,
            annual_revenue=Decimal("2326239.02"),
        ),
    ]

    req = extract_feature_values(rows, "requested_amount")
    assert req.dtype == np.float64
    assert req.tolist() == pytest.approx([12964.83, 334548.78])

    emp = extract_feature_values(rows, "employees")
    assert emp.dtype == np.float64
    assert emp.tolist() == pytest.approx([1.0, 18.0])

    rev = extract_feature_values(rows, "annual_revenue")
    assert rev.dtype == np.float64
    assert rev.tolist() == pytest.approx([162074.97, 2326239.02])

    rev_per_emp = extract_feature_values(rows, "revenue_per_employee")
    assert rev_per_emp.dtype == np.float64
    assert rev_per_emp.tolist() == pytest.approx([162074.97 / 1.0, 2326239.02 / 18.0])

    req_to_rev = extract_feature_values(rows, "requested_to_revenue")
    assert req_to_rev.dtype == np.float64
    assert req_to_rev.tolist() == pytest.approx([12964.83 / 162074.97, 334548.78 / 2326239.02])

    with pytest.raises(ValueError, match="positive"):
        extract_feature_values(
            [FeatureObservation(requested_amount=0.0, employees=5, annual_revenue=1000.0)],
            "requested_amount",
        )
    with pytest.raises(ValueError, match="positive"):
        extract_feature_values(
            [FeatureObservation(requested_amount=100.0, employees=0, annual_revenue=1000.0)],
            "employees",
        )
    with pytest.raises(ValueError, match="positive"):
        extract_feature_values(
            [FeatureObservation(requested_amount=100.0, employees=5, annual_revenue=0.0)],
            "annual_revenue",
        )
    with pytest.raises(ValueError, match="positive"):
        extract_feature_values(
            [FeatureObservation(requested_amount=100.0, employees=5, annual_revenue=-10.0)],
            "revenue_per_employee",
        )
    with pytest.raises(ValueError, match="finite"):
        extract_feature_values(
            [FeatureObservation(requested_amount=math.nan, employees=5, annual_revenue=1000.0)],
            "requested_to_revenue",
        )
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


def test_psi_threshold_boundaries_and_drifted_feature_share() -> None:
    """Enforce 0.10/0.25 PSI boundaries, 40% share for 2/5 flagged, and incomplete suppression."""
    expected_features = tuple(FEATURE_DEFINITIONS.keys())
    assert len(expected_features) == 5

    # Exact boundaries around warning (0.10) and high drift (0.25).
    assert classify_psi_drift(0.0) is PsiDriftSeverity.NONE
    assert classify_psi_drift(0.0999) == "none"
    assert classify_psi_drift(0.10) is PsiDriftSeverity.WARNING
    assert classify_psi_drift(0.2499) == "warning"
    assert classify_psi_drift(0.25) is PsiDriftSeverity.HIGH
    assert classify_psi_drift(0.35) == "high"

    # Two flagged features (one exactly at 0.10, one exceeding both 0.10 and 0.25) -> 2/5 = 0.40.
    two_flagged = {
        "requested_amount": 0.30,
        "employees": 0.10,
        "annual_revenue": 0.0999,
        "revenue_per_employee": 0.0,
        "requested_to_revenue": 0.05,
    }
    assert compute_drifted_feature_share(
        two_flagged, expected_features=expected_features
    ) == pytest.approx(0.4, abs=1e-12)

    # Exactly at 0.25 and below 0.10.
    boundary_high = {
        "requested_amount": 0.25,
        "employees": 0.099999,
        "annual_revenue": 0.0,
        "revenue_per_employee": 0.01,
        "requested_to_revenue": 0.09,
    }
    assert compute_drifted_feature_share(
        boundary_high, expected_features=expected_features
    ) == pytest.approx(0.2, abs=1e-12)

    # Missing or non-finite feature -> suppress aggregate (return None).
    incomplete = {
        "requested_amount": 0.30,
        "employees": 0.10,
        "annual_revenue": 0.01,
        "revenue_per_employee": 0.02,
    }
    assert (
        compute_drifted_feature_share(incomplete, expected_features=expected_features)
        is None
    )
    non_finite = {**two_flagged, "annual_revenue": math.nan}
    assert (
        compute_drifted_feature_share(non_finite, expected_features=expected_features)
        is None
    )
