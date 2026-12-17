"""Check the manifest and company projection with synthetic data."""

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from migrations.seed_data.initial import SECTORS
from src.dataset.generate_seed_data import NACE_BY_ACTIVITY, read_dataset

ROW = {
    "application_id": "TEST-001",
    "company_name": "Example",
    "tax_id": "A12345678",
    "region": "Madrid",
    "sector": "IT Services",
    "employees": 7,
    "annual_revenue": 123456.78,
    "annual_ebitda": -200.01,
    "incorporation_date": None,
}


def write_dataset(path: Path, rows: list[dict], **overrides: object) -> None:
    """Write JSONL with a matching manifest unless overridden."""
    data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    stats = {
        "version": "0.0.1",
        "sha256": hashlib.sha256(data).hexdigest(),
        "row_count": len(rows),
    }
    (path / "dataset.jsonl").write_bytes(data)
    (path / "stats.json").write_text(json.dumps(stats | overrides))


def test_projection(tmp_path: Path) -> None:
    """Keep nullable fields and decimal values while excluding application data."""
    write_dataset(tmp_path, [ROW])
    (row,) = read_dataset(tmp_path)
    assert row.incorporation_date is None
    assert row.annual_revenue == Decimal("123456.78")
    assert row.annual_ebitda == Decimal("-200.01")
    assert "application_id" not in row.model_dump()
    assert len(NACE_BY_ACTIVITY) == 13
    assert set(NACE_BY_ACTIVITY.values()) == {s["nace_code"] for s in SECTORS}


@pytest.mark.parametrize(
    "changes", [{"version": "0.0.2"}, {"sha256": "bad"}, {"row_count": 2}]
)
def test_bad_manifest(tmp_path: Path, changes: dict) -> None:
    """Reject inconsistent data before opening a database connection."""
    write_dataset(tmp_path, [ROW], **changes)
    with pytest.raises(ValueError, match="reference dataset"):
        read_dataset(tmp_path)


@pytest.mark.parametrize(
    "rows", [[], [ROW, ROW], [ROW | {"sector": "Unknown"}], [ROW | {"employees": 0}]]
)
def test_invalid_snapshots(tmp_path: Path, rows: list[dict]) -> None:
    """Reject empty, duplicate, unclassified or invalid snapshots."""
    write_dataset(tmp_path, rows)
    with pytest.raises(ValueError):
        read_dataset(tmp_path)
