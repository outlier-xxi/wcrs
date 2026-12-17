"""Check the manifest and company projection with synthetic data."""

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from migrations.seed_data import read_rows
from src.dataset.generate_seed_data import (
    DATASET_DIR,
    NACE_BY_ACTIVITY,
    SEED_DIR,
    generate,
    read_dataset,
)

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
    assert set(NACE_BY_ACTIVITY.values()) == {
        s["nace_code"] for s in read_rows("sectors", 5)
    }


def test_generate(tmp_path: Path) -> None:
    """Merge activities and link companies and details without application data."""
    second = ROW | {
        "tax_id": "B12345678",
        "sector": "IT / Software",
        "incorporation_date": "2021-06-02",
        "annual_ebitda": None,
    }
    write_dataset(tmp_path, [ROW, second])
    output = tmp_path / "seeds"
    generate(tmp_path, output)

    def records(table: str) -> list[dict]:
        path = output / f"{table}.jsonl"
        return [json.loads(line) for line in path.read_bytes().splitlines()]

    assert {path.stem for path in output.iterdir()} == {
        "companies",
        "company_details",
        "regions",
        "sectors",
        "models",
        "model_versions",
    }
    assert records("regions") == [{"name": "Madrid", "ine_community_code": "13"}]
    (sector,) = records("sectors")
    assert sector["nace_code"] == "K"
    first, other = records("companies")
    assert first == {
        "tax_id": ROW["tax_id"],
        "name": "Example",
        "incorporation_date": None,
        "ine_community_code": "13",
        "nace_code": "K",
    }
    assert other["incorporation_date"] == "2021-06-02"
    details, other_details = records("company_details")
    assert details == {
        "tax_id": first["tax_id"],
        "effective_at": "2025-12-31T00:00:00+00:00",
        "employees": 7,
        "annual_revenue": "123456.78",
        "annual_ebitda": "-200.01",
        "currency": "EUR",
        "source": "seed_data",
    }
    assert other_details["tax_id"] == other["tax_id"]
    assert other_details["annual_ebitda"] is None


@pytest.mark.skipif(not DATASET_DIR.exists(), reason="Requires local dataset 0.0.1")
def test_shipped_seeds_match_dataset(tmp_path: Path) -> None:
    """Regenerate the shipped JSONL files byte for byte when the source is present."""
    generate(DATASET_DIR, tmp_path)
    for path in tmp_path.glob("*.jsonl"):
        assert path.read_bytes() == (SEED_DIR / path.name).read_bytes()


@pytest.mark.parametrize(
    "changes", [{"version": "0.0.2"}, {"sha256": "bad"}, {"row_count": 2}]
)
def test_bad_manifest(tmp_path: Path, changes: dict) -> None:
    """Reject inconsistent data before writing any seed files."""
    write_dataset(tmp_path, [ROW], **changes)
    with pytest.raises(ValueError, match="reference dataset"):
        generate(tmp_path, tmp_path / "seeds")
    assert not (tmp_path / "seeds").exists()


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [ROW, ROW],
        [ROW | {"sector": "Unknown"}],
        [ROW | {"region": "Unknown"}],
        [ROW | {"employees": 0}],
    ],
)
def test_invalid_snapshots(tmp_path: Path, rows: list[dict]) -> None:
    """Reject empty, duplicate, unclassified or invalid snapshots."""
    write_dataset(tmp_path, rows)
    with pytest.raises(ValueError):
        read_dataset(tmp_path)
