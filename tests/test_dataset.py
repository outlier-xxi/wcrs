"""Tests for the reference dataset generator."""

import csv
import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from src.dataset.generate import app, generate, prepare_application

APPLICATION = {
    "application_id": "RAW-0001",
    "company_name": "Ejemplo S.L.",
    "tax_id": " b-0012 3456 ",
    "sector": "construction ",
    "region": "Cataluna",
    "incorporation_date": "03/04/2020",
    "employees": "10",
    "annual_revenue": "240000.50",
    "annual_ebitda": "-1200.25",
    "requested_amount": "4000.75",
    "source_system": "manual_entry",
    "notes": "Duplicate submission?",
}


@pytest.mark.parametrize(
    ("options", "filename", "version"),
    [
        ([], "raw_applications.csv", "0.0.1"),
        (["--version", "1.2.3", "--csv-filename", "export.csv"], "export.csv", "1.2.3"),
    ],
)
def test_cli(tmp_path: Path, options: list[str], filename: str, version: str) -> None:
    """Read from the selected directory and use the same version in both outputs."""
    with (tmp_path / filename).open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=APPLICATION)
        writer.writeheader()
        writer.writerow(APPLICATION)

    result = CliRunner().invoke(app, ["--data-dir", str(tmp_path), *options])
    assert result.exit_code == 0, result.output
    output = tmp_path / "dataset" / version
    data = (output / "dataset.jsonl").read_bytes()
    assert json.loads(data)["application_id"] == APPLICATION["application_id"]
    assert json.loads((output / "stats.json").read_bytes()) == {
        "version": version,
        "row_count": 1,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


@pytest.mark.parametrize(
    "options",
    [
        ["--version", ".."],
        ["--csv-filename", "../input.csv"],
        ["--csv-filename", "missing.csv"],
    ],
)
def test_cli_invalid_input(tmp_path: Path, options: list[str]) -> None:
    """Reject invalid paths before creating any output."""
    (tmp_path / "raw_applications.csv").touch()
    result = CliRunner().invoke(app, ["--data-dir", str(tmp_path), *options])
    assert result.exit_code == 2
    assert not (tmp_path / "dataset").exists()


def test_generate(tmp_path: Path) -> None:
    """Keep originals, all columns and reproducible file statistics."""
    source = tmp_path / "applications.csv"
    output = tmp_path / "0.0.1"
    copy = APPLICATION | {"application_id": "RAW-0001-DUP", "tax_id": "B00123456"}
    second = APPLICATION | {
        "application_id": "RAW-0002",
        "incorporation_date": "2021-06-02",
    }
    rows = [
        copy,
        second,
        APPLICATION,
        APPLICATION,
        APPLICATION | {"employees": "0", "application_id": "RAW-0003"},
    ]

    def generate_bytes(order: list[dict[str, str]]) -> bytes:
        """Generate the dataset from the given input order."""
        with source.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=APPLICATION)
            writer.writeheader()
            writer.writerows(order)

        generate(source, output)
        return (output / "dataset.jsonl").read_bytes()

    data = generate_bytes(rows)
    assert generate_bytes(rows[::-1]) == data
    first, last = map(json.loads, data.splitlines())
    assert first == APPLICATION | {
        "tax_id": "B00123456",
        "sector": "Construction",
        "region": "Catalunya",
        "incorporation_date": "2020-04-03",
        "employees": 10,
        "annual_revenue": 240000.50,
        "annual_ebitda": -1200.25,
        "requested_amount": 4000.75,
    }
    assert last == first | {
        "application_id": "RAW-0002",
        "incorporation_date": "2021-06-02",
    }
    assert data.endswith(b"\n")
    assert json.loads((output / "stats.json").read_bytes()) == {
        "version": "0.0.1",
        "row_count": 2,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


@pytest.mark.parametrize("token", ["", "NA", "n/a", "null"])
def test_missing_values(token: str) -> None:
    """Require headcount but allow missing dates, notes and EBITDA."""
    assert prepare_application(APPLICATION | {"employees": token}) is None
    optional = dict.fromkeys(
        ["incorporation_date", "annual_ebitda", "notes", "sector", "region"], token
    )
    result = prepare_application(APPLICATION | optional)
    assert result is not None
    assert all(result[key] is None for key in optional)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  FOOD   MANUFACTURING ", "Food Manufacturing"),
        ("food manuf.", "Food Manufacturing"),
        ("Food & Beverage Mfg", "Food & Beverage Manufacturing"),
        ("it services", "IT Services"),
        ("IT / Software", "IT / Software"),
        ("Information Technology", "Information Technology"),
        ("RETAIL", "Retail"),
        ("Retail Trade", "Retail Trade"),
        ("Retail / Wholesale", "Retail / Wholesale"),
        ("Building & Construction", "Building & Construction"),
        ("consultancy ", "Consultancy"),
        ("Management Consultancy", "Management Consultancy"),
        ("Business Consulting", "Business Consulting"),
    ],
)
def test_sector_spelling(raw: str, expected: str) -> None:
    """Keep distinct activities separate when standardizing sector labels."""
    result = prepare_application(APPLICATION | {"sector": raw})
    assert result is not None
    assert result["sector"] == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" Cataluna ", "Catalunya"),
        ("CATALUNYA", "Catalunya"),
        ("Galicia", "Galicia"),
        ("madrid", "Madrid"),
        ("Valencia", "Valencia"),
        ("andalucia", "Andalucia"),
        ("PAIS   VASCO", "Pais Vasco"),
    ],
)
def test_region_names(raw: str, expected: str) -> None:
    """Use the six region names from the EDA notebook."""
    result = prepare_application(APPLICATION | {"region": raw})
    assert result is not None
    assert result["region"] == expected


@pytest.mark.parametrize("employees", ["0", "-3"])
def test_nonpositive_employees(employees: str) -> None:
    """Exclude nonpositive headcounts."""
    assert prepare_application(APPLICATION | {"employees": employees}) is None


@pytest.mark.parametrize(
    "application_id",
    [
        "RAW-0042",
        "RAW-0009",
        "RAW-0013",
        "RAW-0075",
        "RAW-0081",
        "RAW-0084",
        "RAW-0087",
        "RAW-0127",
        "RAW-0146",
    ],
)
def test_excluded_applications(application_id: str) -> None:
    """Remove the headcount outlier and eight uncertain revenues."""
    row = APPLICATION | {"application_id": application_id, "annual_ebitda": "n/a"}
    assert prepare_application(row) is None


@pytest.mark.parametrize(
    "application_id", ["RAW-0043", "RAW-0049", "RAW-0086", "RAW-0155"]
)
def test_revenue_corrections(application_id: str) -> None:
    """Scale the four documented applications and still exclude unverified rows."""
    row = APPLICATION | {"application_id": application_id, "annual_revenue": "3225.09"}
    result = prepare_application(row)
    assert result is not None
    assert result["annual_revenue"] == 3_225_090
    assert prepare_application(row | {"notes": "Data entry - unverified"}) is None
