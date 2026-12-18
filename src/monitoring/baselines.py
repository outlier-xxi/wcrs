"""Offline model prediction baseline builder, validator, and read-only cache."""

import hashlib
import json
import math
import re
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

import typer
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.scoring.contracts import ModelInput
from src.scoring.registry import (
    IMPLEMENTATIONS_BY_KEY,
    IMPLEMENTATIONS_BY_QUALIFIED_NAME,
    ModelImplementationSpec,
    ModelRegistryError,
    prepare_model_version_params,
    smoke_test_model,
    verify_and_load_model_version,
)

_DATASET_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

app = typer.Typer(
    add_completion=False,
    help="Build immutable offline high-risk prediction baselines per model and dataset.",
)


class BaselineError(ValueError):
    """Raised when an on-disk model baseline file is corrupted or invalid."""


def _validate_dataset_version(version: str) -> None:
    """Ensure dataset version is a safe single path segment."""
    if not _DATASET_VERSION_RE.fullmatch(version) or ".." in version:
        raise BaselineError(f"Invalid dataset version: {version!r}")


def _validate_model_version(version: UUID | str) -> str:
    """Normalize and validate model version as a canonical lowercase UUID string."""
    try:
        parsed = version if isinstance(version, UUID) else UUID(str(version))
    except (ValueError, TypeError) as exc:
        raise BaselineError(f"Invalid model version UUID: {version!r}") from exc
    return str(parsed)


def _canonical_sha256(payload: dict[str, object]) -> str:
    """Compute canonical SHA-256 over a JSON-serializable dict."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ModelBaseline(BaseModel):
    """Immutable offline high-risk prediction baseline for one model and dataset pair."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    model_version: str
    dataset_version: str = Field(min_length=1)
    dataset_row_count: int = Field(gt=0)
    dataset_sha256: str
    implementation: str = Field(min_length=1)
    code_version: str = Field(min_length=1)
    params_sha256: str
    high_risk_count: int = Field(ge=0)
    high_risk_share: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    baseline_sha256: str

    @model_validator(mode="after")
    def _validate_baseline(self) -> ModelBaseline:
        """Verify identifiers, ratio consistency, and canonical SHA-256 checksum."""
        normalized_uuid = _validate_model_version(self.model_version)
        if self.model_version != normalized_uuid:
            raise ValueError("model_version must be a canonical lowercase UUID string")
        _validate_dataset_version(self.dataset_version)
        for digest_name, digest_val in (
            ("dataset_sha256", self.dataset_sha256),
            ("params_sha256", self.params_sha256),
            ("baseline_sha256", self.baseline_sha256),
        ):
            if not _SHA256_RE.fullmatch(digest_val):
                raise ValueError(f"{digest_name} must be a 64-character lowercase hex digest")
        if self.high_risk_count > self.dataset_row_count:
            raise ValueError("high_risk_count cannot exceed dataset_row_count")
        expected_share = self.high_risk_count / self.dataset_row_count
        if not math.isclose(self.high_risk_share, expected_share, rel_tol=1e-9, abs_tol=1e-12):
            raise ValueError("high_risk_share does not match high_risk_count / dataset_row_count")
        payload = self.model_dump(mode="json", exclude={"baseline_sha256"})
        if self.baseline_sha256 != _canonical_sha256(payload):
            raise ValueError("Baseline checksum mismatch")
        return self


def _resolve_implementation_spec(implementation: str) -> ModelImplementationSpec:
    """Resolve either an implementation key or qualified class name."""
    spec = IMPLEMENTATIONS_BY_KEY.get(implementation) or IMPLEMENTATIONS_BY_QUALIFIED_NAME.get(
        implementation
    )
    if spec is None:
        raise ValueError(f"Unsupported model implementation: {implementation!r}")
    return spec


def _parse_decimal(value: object, *, field_name: str) -> Decimal:
    """Parse a JSON numeric/string field into Decimal without bool coercion."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal, str)):
        raise TypeError(f"Invalid {field_name} value in dataset row")
    return Decimal(str(value))


def _read_validated_dataset_inputs(
    dataset_dir: Path,
) -> tuple[str, int, str, list[ModelInput]]:
    """Read and checksum-verify a reference dataset into ModelInput rows."""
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
    if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count <= 0 or len(lines) != row_count:
        raise ValueError("Invalid reference dataset row count")
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError("Invalid reference dataset SHA-256")

    inputs: list[ModelInput] = []
    for line in lines:
        row = json.loads(line, parse_float=Decimal)
        employees = row.get("employees")
        if isinstance(employees, bool) or not isinstance(employees, int):
            raise TypeError("Invalid employees value in dataset row")
        inputs.append(
            ModelInput(
                annual_revenue=_parse_decimal(row.get("annual_revenue"), field_name="annual_revenue"),
                employees=employees,
                requested_amount=_parse_decimal(row.get("requested_amount"), field_name="requested_amount"),
            )
        )
    return version, row_count, actual_sha, inputs


def build_baseline(
    *,
    dataset_dir: Path,
    output_dir: Path,
    model_version: UUID | str,
    implementation: str,
    params: Mapping[str, Any],
    code_version: str | None = None,
    artifact_hash: bytes | bytearray | memoryview | None = None,
    artifact_format: str = "json",
    artifact_uri: str | None = None,
) -> Path:
    """Evaluate a verified model version on a validated dataset and write an immutable baseline."""
    canonical_model_version = _validate_model_version(model_version)
    dataset_version, row_count, dataset_sha256, model_inputs = _read_validated_dataset_inputs(
        dataset_dir
    )

    spec = _resolve_implementation_spec(implementation)
    resolved_code_version = code_version if code_version is not None else spec.code_version
    try:
        serialized_params, computed_hash = prepare_model_version_params(spec, params)
        resolved_hash = bytes(artifact_hash) if artifact_hash is not None else computed_hash
        model = verify_and_load_model_version(
            implementation=spec.qualified_name,
            code_version=resolved_code_version,
            params=serialized_params,
            artifact_hash=resolved_hash,
            artifact_format=artifact_format,
            artifact_uri=artifact_uri,
        )
        smoke_test_model(model)
    except ModelRegistryError as exc:
        raise ValueError(f"Failed to verify model version {canonical_model_version}: {exc}") from exc

    target_path = output_dir / "baselines" / dataset_version / f"{canonical_model_version}.json"
    if target_path.exists():
        raise FileExistsError(f"Model baseline already exists and is immutable: {target_path}")

    high_risk_count = sum(
        1 for item in model_inputs if model.predict(item).risk_label == "high_risk"
    )
    unsigned_payload: dict[str, object] = {
        "schema_version": "1.0",
        "model_version": canonical_model_version,
        "dataset_version": dataset_version,
        "dataset_row_count": row_count,
        "dataset_sha256": dataset_sha256,
        "implementation": spec.qualified_name,
        "code_version": resolved_code_version,
        "params_sha256": resolved_hash.hex(),
        "high_risk_count": high_risk_count,
        "high_risk_share": high_risk_count / row_count,
    }
    baseline = ModelBaseline.model_validate(
        {**unsigned_payload, "baseline_sha256": _canonical_sha256(unsigned_payload)}
    )

    target_path.parent.mkdir(parents=True, exist_ok=True)
    with target_path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(baseline.model_dump(mode="json"), indent=2) + "\n")
    return target_path


class BaselineStore:
    """Read-only, validating, in-memory cache of offline model baselines."""

    def __init__(self, profiles_dir: Path) -> None:
        self._baselines_dir = profiles_dir / "baselines"
        self._resolved_root = self._baselines_dir.resolve()
        self._cache: dict[tuple[str, str], ModelBaseline] = {}

    def get(
        self,
        dataset_version: str | None,
        model_version: UUID | str,
    ) -> ModelBaseline | None:
        """Load, validate, and cache an available baseline; return None if absent."""
        canonical_model_version = _validate_model_version(model_version)
        if not dataset_version:
            return None
        _validate_dataset_version(dataset_version)

        cache_key = (dataset_version, canonical_model_version)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached

        baseline_path = (
            self._baselines_dir / dataset_version / f"{canonical_model_version}.json"
        ).resolve()
        if not baseline_path.is_relative_to(self._resolved_root):
            raise BaselineError(
                f"Invalid baseline path for ({dataset_version!r}, {canonical_model_version!r})"
            )
        if not baseline_path.exists():
            return None
        if not baseline_path.is_file():
            raise BaselineError(f"Corrupted baseline path is not a file: {baseline_path}")

        try:
            raw = json.loads(baseline_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BaselineError(
                f"Failed to parse model baseline for ({dataset_version!r}, {canonical_model_version!r}): {exc}"
            ) from exc

        try:
            baseline = ModelBaseline.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            raise BaselineError(
                f"Invalid model baseline for ({dataset_version!r}, {canonical_model_version!r}): {exc}"
            ) from exc

        if (
            baseline.dataset_version != dataset_version
            or baseline.model_version != canonical_model_version
        ):
            raise BaselineError(
                f"Baseline identity mismatch for ({dataset_version!r}, {canonical_model_version!r})"
            )

        self._cache[cache_key] = baseline
        return baseline


def _load_model_record_from_file(
    path: Path,
    *,
    requested_version: str | None,
) -> dict[str, Any]:
    """Load one model version JSON record from a JSON or JSONL metadata file."""
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        raise ValueError(f"Model version file is empty: {path}")
    records = [json.loads(line) for line in lines]
    if requested_version is not None:
        normalized = _validate_model_version(requested_version)
        for rec in records:
            if _validate_model_version(rec["version"]) == normalized:
                return rec
        raise ValueError(f"Model version {normalized} not found in {path}")
    if len(records) != 1:
        raise ValueError(
            f"Model version file {path} has {len(records)} entries; specify --model-version"
        )
    return records[0]


@app.command()
def build(
    dataset_dir: Annotated[
        Path,
        typer.Option(help="Path to validated dataset directory containing dataset.jsonl and stats.json."),
    ] = Path("data/dataset/0.0.1"),
    output_dir: Annotated[
        Path,
        typer.Option(help="Profiles root directory where baselines/<dataset>/<model>.json is written."),
    ] = Path("profiles"),
    model_version: Annotated[
        str | None,
        typer.Option(help="Model version UUIDv7 (required unless --model-version-file has one entry)."),
    ] = None,
    model_version_file: Annotated[
        Path | None,
        typer.Option(help="Optional JSON/JSONL file (e.g. migrations/seed_data/model_versions.jsonl)."),
    ] = None,
    implementation: Annotated[
        str | None,
        typer.Option(help="Model implementation key or qualified class name."),
    ] = None,
    params_json: Annotated[
        str | None,
        typer.Option(help="JSON object of model parameters."),
    ] = None,
    code_version: Annotated[
        str | None,
        typer.Option(help="Optional expected code_version Git SHA."),
    ] = None,
) -> None:
    """Build an immutable offline model baseline high-risk share file."""
    try:
        if model_version_file is not None:
            record = _load_model_record_from_file(
                model_version_file, requested_version=model_version
            )
            resolved_version = str(record["version"])
            resolved_impl = implementation or str(record["implementation"])
            resolved_params = (
                json.loads(params_json) if params_json is not None else record["params"]
            )
            resolved_code_version = code_version or record.get("code_version")
            declared_ds = record.get("training_dataset_version")
            if declared_ds is not None:
                stats_version = json.loads(
                    (dataset_dir / "stats.json").read_text(encoding="utf-8")
                ).get("version")
                if declared_ds != stats_version:
                    raise ValueError(
                        f"Model training_dataset_version {declared_ds!r} does not match dataset version {stats_version!r}"
                    )
        else:
            if model_version is None or implementation is None or params_json is None:
                raise ValueError(
                    "Specify either --model-version-file or all of --model-version, --implementation, and --params-json"
                )
            resolved_version = model_version
            resolved_impl = implementation
            resolved_params = json.loads(params_json)
            resolved_code_version = code_version

        output_path = build_baseline(
            dataset_dir=dataset_dir,
            output_dir=output_dir,
            model_version=resolved_version,
            implementation=resolved_impl,
            params=resolved_params,
            code_version=resolved_code_version,
        )
    except (FileExistsError, ValueError, TypeError, OSError, json.JSONDecodeError, KeyError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Wrote immutable model baseline to {output_path}")


if __name__ == "__main__":
    app()
