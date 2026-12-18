"""Offline immutable reference profile builder, validator, and read-only cache."""

import hashlib
import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal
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
from src.monitoring.stats import build_feature_histogram

_DATASET_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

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
        _validate_dataset_version(self.dataset_version)
        if not _SHA256_RE.fullmatch(self.dataset_sha256):
            raise ValueError("dataset_sha256 must be a 64-character lowercase hex digest")
        if not _SHA256_RE.fullmatch(self.profile_sha256):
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
        expected_sha = _canonical_sha256(payload)
        if self.profile_sha256 != expected_sha:
            raise ValueError("Profile checksum mismatch")
        return self


@dataclass(frozen=True)
class ValidatedProfile:
    """Validated reference profile paired with prebuilt NumPy arrays for KS."""

    profile: ReferenceProfile
    sorted_arrays: dict[str, NDArray[np.float64]]


def _validate_dataset_version(version: str) -> None:
    """Ensure dataset version is a safe single path segment."""
    if not _DATASET_VERSION_RE.fullmatch(version) or ".." in version:
        raise ProfileError(f"Invalid dataset version: {version!r}")


def _canonical_sha256(payload: dict[str, object]) -> str:
    """Compute canonical SHA-256 over a JSON-serializable dict."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_validated_dataset(
    dataset_dir: Path,
) -> tuple[str, int, str, list[FeatureObservation]]:
    """Read and checksum-verify a reference dataset directory."""
    stats_path = dataset_dir / "stats.json"
    jsonl_path = dataset_dir / "dataset.jsonl"
    if not stats_path.is_file() or not jsonl_path.is_file():
        raise ValueError(f"Dataset directory missing stats.json or dataset.jsonl: {dataset_dir}")

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    version = str(stats.get("version", ""))
    _validate_dataset_version(version)
    row_count = stats.get("row_count")
    expected_sha = stats.get("sha256")
    raw_bytes = jsonl_path.read_bytes()
    lines = raw_bytes.splitlines()
    if not isinstance(row_count, int) or row_count <= 0 or len(lines) != row_count:
        raise ValueError("Invalid reference dataset row count")
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError("Invalid reference dataset SHA-256")

    observations: list[FeatureObservation] = []
    for line_num, line in enumerate(lines, start=1):
        row = json.loads(line, parse_float=Decimal)
        for col in ("requested_amount", "employees", "annual_revenue"):
            if col not in row:
                raise ValueError(f"Dataset row {line_num} missing required column {col!r}")
        observations.append(
            FeatureObservation(
                requested_amount=row["requested_amount"],
                employees=row["employees"],
                annual_revenue=row["annual_revenue"],
            )
        )

    return version, row_count, actual_sha, observations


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
        {**unsigned_payload, "profile_sha256": _canonical_sha256(unsigned_payload)}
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
        _validate_dataset_version(dataset_version)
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
    except (FileExistsError, ValueError, OSError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Wrote immutable reference profile to {output_path}")


if __name__ == "__main__":
    app()
