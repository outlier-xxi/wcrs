"""Shared dataset manifest, checksum, and identifier validation helpers."""

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

DATASET_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ValidatedDatasetManifest:
    """Checksum-verified dataset manifest and parsed JSONL rows."""

    version: str
    row_count: int
    sha256: str
    rows: list[dict[str, Any]]


def validate_dataset_version(
    version: str,
    *,
    error_cls: type[ValueError] = ValueError,
) -> None:
    """Ensure dataset version is a safe single path segment."""
    if not isinstance(version, str) or not DATASET_VERSION_RE.fullmatch(version) or ".." in version:
        raise error_cls(f"Invalid dataset version: {version!r}")


def canonical_sha256(payload: dict[str, object]) -> str:
    """Compute canonical SHA-256 over a JSON-serializable dict."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_dataset_employees(value: object) -> int:
    """Parse dataset employees as a non-boolean positive integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("Invalid employees value in dataset row")
    return value


def parse_dataset_decimal(value: object, *, field_name: str) -> Decimal:
    """Parse a JSON numeric or string field into Decimal without bool coercion."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal, str)):
        raise TypeError(f"Invalid {field_name} value in dataset row")
    return Decimal(str(value))


def read_validated_dataset_manifest(
    dataset_dir: Path,
    *,
    error_cls: type[ValueError] = ValueError,
) -> ValidatedDatasetManifest:
    """Read and checksum-verify stats.json and dataset.jsonl in a dataset directory."""
    stats_path = dataset_dir / "stats.json"
    jsonl_path = dataset_dir / "dataset.jsonl"
    if not stats_path.is_file() or not jsonl_path.is_file():
        raise ValueError(
            f"Dataset directory missing stats.json or dataset.jsonl: {dataset_dir}"
        )

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    if not isinstance(stats, dict):
        raise TypeError("Invalid reference dataset stats.json payload")

    version = str(stats.get("version", ""))
    validate_dataset_version(version, error_cls=error_cls)
    row_count = stats.get("row_count")
    expected_sha = stats.get("sha256")
    raw_bytes = jsonl_path.read_bytes()
    lines = raw_bytes.splitlines()
    if (
        isinstance(row_count, bool)
        or not isinstance(row_count, int)
        or row_count <= 0
        or len(lines) != row_count
    ):
        raise ValueError("Invalid reference dataset row count")

    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError("Invalid reference dataset SHA-256")

    rows: list[dict[str, Any]] = []
    for line_num, line in enumerate(lines, start=1):
        row = json.loads(line, parse_float=Decimal)
        if not isinstance(row, dict):
            raise TypeError(f"Dataset row {line_num} must be a JSON object")
        rows.append(row)

    return ValidatedDatasetManifest(
        version=version,
        row_count=row_count,
        sha256=actual_sha,
        rows=rows,
    )
