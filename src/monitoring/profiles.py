"""Offline immutable reference profile builder, validator, and read-only cache."""

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
import typer
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.monitoring.features import (
    FEATURE_DEFINITIONS,
    FeatureObservation,
    extract_feature_values,
)
from src.monitoring.manifest import (
    SHA256_RE,
    canonical_sha256,
    parse_dataset_decimal,
    parse_dataset_employees,
    read_validated_dataset_manifest,
    validate_dataset_version,
)
from src.monitoring.stats import build_feature_histogram

app = typer.Typer(
    add_completion=False,
    help="Build immutable reference drift profiles from a validated dataset version.",
)


class ProfileError(ValueError):
    """Raised when a reference profile is missing, corrupted, or invalid."""


class FeatureProfile(BaseModel):
    """Reference histogram and sorted baseline observations for one feature."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    source_columns: tuple[str, ...] = Field(min_length=1)
    bin_edges: tuple[float, ...] = Field(min_length=2)
    reference_proportions: tuple[float, ...] = Field(min_length=1)
    sorted_values: tuple[float, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_invariants(self) -> FeatureProfile:
        """Ensure finite monotonic bin edges, normalized proportions, and sorted values."""
        edges = self.bin_edges
        if any(not math.isfinite(x) for x in edges):
            raise ValueError("bin_edges must be finite")
        if any(edges[i] >= edges[i + 1] for i in range(len(edges) - 1)):
            raise ValueError("bin_edges must be strictly increasing")
        if len(self.reference_proportions) != len(edges) - 1:
            raise ValueError("reference_proportions length must match bin_edges - 1")
        if any(not math.isfinite(p) or p < 0.0 for p in self.reference_proportions):
            raise ValueError("reference_proportions must be finite and non-negative")
        if not math.isclose(
            sum(self.reference_proportions), 1.0, rel_tol=1e-6, abs_tol=1e-6
        ):
            raise ValueError("reference_proportions must sum to 1.0")
        values = self.sorted_values
        if any(not math.isfinite(v) for v in values):
            raise ValueError("sorted_values must be finite")
        if any(values[i] > values[i + 1] for i in range(len(values) - 1)):
            raise ValueError("sorted_values must be sorted in ascending order")
        return self


class ReferenceProfile(BaseModel):
    """Immutable reference dataset drift profile."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    dataset_version: str = Field(min_length=1)
    dataset_row_count: int = Field(gt=0)
    dataset_sha256: str
    psi_epsilon: float = Field(gt=0, allow_inf_nan=False)
    features: dict[str, FeatureProfile]
    profile_sha256: str

    @model_validator(mode="after")
    def _validate_profile(self) -> ReferenceProfile:
        """Validate version format, hex digests, feature completeness, and checksum."""
        validate_dataset_version(self.dataset_version, error_cls=ProfileError)
        if not SHA256_RE.fullmatch(self.dataset_sha256):
            raise ValueError("dataset_sha256 must be a 64-character lowercase hex digest")
        if not SHA256_RE.fullmatch(self.profile_sha256):
            raise ValueError("profile_sha256 must be a 64-character lowercase hex digest")
        missing_features = [name for name in FEATURE_DEFINITIONS if name not in self.features]
        if missing_features:
            raise ValueError(
                f"Profile is missing required features: {', '.join(missing_features)}"
            )
        for key, feature in self.features.items():
            if feature.name != key:
                raise ValueError(f"Feature key {key!r} does not match {feature.name!r}")
            if len(feature.sorted_values) != self.dataset_row_count:
                raise ValueError(
                    f"Feature {key!r} sorted_values length must match dataset_row_count"
                )
        payload = self.model_dump(mode="json", exclude={"profile_sha256"})
        expected_sha = canonical_sha256(payload)
        if self.profile_sha256 != expected_sha:
            raise ValueError("Profile checksum mismatch")
        return self


@dataclass(frozen=True)
class ValidatedProfile:
    """Validated reference profile paired with prebuilt NumPy arrays for KS."""

    profile: ReferenceProfile
    sorted_arrays: dict[str, NDArray[np.float64]]


def _read_validated_dataset(
    dataset_dir: Path,
) -> tuple[str, int, str, list[FeatureObservation]]:
    """Read and checksum-verify a reference dataset directory."""
    manifest = read_validated_dataset_manifest(dataset_dir, error_cls=ProfileError)
    observations: list[FeatureObservation] = []
    for line_num, row in enumerate(manifest.rows, start=1):
        for col in ("requested_amount", "employees", "annual_revenue"):
            if col not in row:
                raise ValueError(f"Dataset row {line_num} missing required column {col!r}")
        observations.append(
            FeatureObservation(
                requested_amount=parse_dataset_decimal(
                    row["requested_amount"], field_name="requested_amount"
                ),
                employees=parse_dataset_employees(row["employees"]),
                annual_revenue=parse_dataset_decimal(
                    row["annual_revenue"], field_name="annual_revenue"
                ),
            )
        )

    return manifest.version, manifest.row_count, manifest.sha256, observations


def build_profile(
    dataset_dir: Path,
    output_dir: Path,
    *,
    num_bins: int = 10,
    psi_epsilon: float = 1e-4,
) -> Path:
    """Build and write an immutable profile.json for a validated dataset version."""
    version, row_count, dataset_sha256, observations = _read_validated_dataset(dataset_dir)
    target_path = output_dir / version / "profile.json"
    if target_path.exists():
        raise FileExistsError(f"Profile already exists and is immutable: {target_path}")

    features_payload: dict[str, dict[str, object]] = {}
    for feature_name, definition in FEATURE_DEFINITIONS.items():
        values = extract_feature_values(observations, feature_name)
        bin_edges, proportions = build_feature_histogram(values, num_bins=num_bins)
        sorted_vals = tuple(float(v) for v in np.sort(values))
        features_payload[feature_name] = FeatureProfile(
            name=definition.name,
            description=definition.description,
            source_columns=definition.source_columns,
            bin_edges=bin_edges,
            reference_proportions=proportions,
            sorted_values=sorted_vals,
        ).model_dump(mode="json")

    unsigned_payload: dict[str, object] = {
        "schema_version": "1.0",
        "dataset_version": version,
        "dataset_row_count": row_count,
        "dataset_sha256": dataset_sha256,
        "psi_epsilon": psi_epsilon,
        "features": features_payload,
    }
    profile = ReferenceProfile.model_validate(
        {**unsigned_payload, "profile_sha256": canonical_sha256(unsigned_payload)}
    )

    target_path.parent.mkdir(parents=True, exist_ok=True)
    with target_path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(profile.model_dump(mode="json"), indent=2) + "\n")
    return target_path


class ProfileStore:
    """Read-only, validating, in-memory cache of reference dataset profiles."""

    def __init__(self, profiles_dir: Path) -> None:
        self._profiles_dir = profiles_dir
        self._resolved_root = profiles_dir.resolve()
        self._cache: dict[str, ValidatedProfile] = {}

    def get(self, dataset_version: str) -> ValidatedProfile:
        """Load, validate, and cache the profile matching dataset_version."""
        validate_dataset_version(dataset_version, error_cls=ProfileError)
        cached = self._cache.get(dataset_version)
        if cached is not None:
            return cached

        profile_path = (self._profiles_dir / dataset_version / "profile.json").resolve()
        if not profile_path.is_relative_to(self._resolved_root):
            raise ProfileError(f"Invalid dataset version path: {dataset_version!r}")
        if not profile_path.is_file():
            raise ProfileError(
                f"Missing reference profile for dataset version {dataset_version!r}"
            )

        try:
            raw = json.loads(profile_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ProfileError(
                f"Failed to parse reference profile for {dataset_version!r}: {exc}"
            ) from exc

        try:
            profile = ReferenceProfile.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            raise ProfileError(
                f"Invalid reference profile for {dataset_version!r}: {exc}"
            ) from exc

        if profile.dataset_version != dataset_version:
            raise ProfileError(
                f"Profile dataset_version {profile.dataset_version!r} does not match {dataset_version!r}"
            )

        sorted_arrays = {
            name: np.asarray(feat.sorted_values, dtype=np.float64)
            for name, feat in profile.features.items()
        }
        validated = ValidatedProfile(profile=profile, sorted_arrays=sorted_arrays)
        self._cache[dataset_version] = validated
        return validated


@app.command()
def build(
    dataset_dir: Annotated[
        Path,
        typer.Option(help="Path to validated dataset directory containing dataset.jsonl and stats.json."),
    ] = Path("data/dataset/0.0.1"),
    output_dir: Annotated[
        Path,
        typer.Option(help="Root directory where <version>/profile.json will be written."),
    ] = Path("profiles"),
    num_bins: Annotated[
        int,
        typer.Option(min=1, help="Target number of quantile PSI bins."),
    ] = 10,
    psi_epsilon: Annotated[
        float,
        typer.Option(help="Floor smoothing constant for empty PSI bins."),
    ] = 1e-4,
) -> None:
    """Build an immutable offline reference profile from a validated dataset."""
    try:
        output_path = build_profile(
            dataset_dir,
            output_dir,
            num_bins=num_bins,
            psi_epsilon=psi_epsilon,
        )
    except (FileExistsError, ValueError, TypeError, OSError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Wrote immutable reference profile to {output_path}")


if __name__ == "__main__":
    app()
