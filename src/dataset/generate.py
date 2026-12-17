"""Generate the reference dataset with `uv run python src/dataset/generate.py`."""

import csv
import hashlib
import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import typer

app = typer.Typer(add_completion=False)

VERSION = "0.0.1"
DATA_DIR = Path(__file__).resolve().parents[2] / "data"
MISSING = {"", "NA", "n/a", "null"}
SECTOR_WORDS = {"it": "IT", "manuf.": "Manufacturing", "mfg": "Manufacturing"}
REGION_ALIASES = {
    "Cataluna": "Catalunya",
    "Cataluña": "Catalunya",
    "Andalucía": "Andalucia",
    "País Vasco": "Pais Vasco",
}

# Unit corrections are specific to the applications reviewed in docs/notes.md.
REVENUE_IN_THOUSANDS = {"RAW-0043", "RAW-0049", "RAW-0086", "RAW-0155"}
UNCERTAIN_REVENUE = {
    "RAW-0009",
    "RAW-0013",
    "RAW-0075",
    "RAW-0081",
    "RAW-0084",
    "RAW-0087",
    "RAW-0127",
    "RAW-0146",
}

type Application = dict[str, str | int | float | None]


def prepare_application(row: dict[str, str]) -> Application | None:
    """Normalize an original application and exclude ineligible rows."""
    application_id = row["application_id"]
    if application_id == "RAW-0042" or application_id in UNCERTAIN_REVENUE:
        return None
    if row["employees"] in MISSING:
        return None
    employees = int(row["employees"])
    if employees <= 0:
        return None

    revenue = Decimal(row["annual_revenue"])
    if application_id in REVENUE_IN_THOUSANDS:
        revenue *= 1000
    # RAW-0049 has a known revenue scale but is still unverified.
    if row["notes"] == "Data entry - unverified":
        return None

    result: Application = {
        key: None if value in MISSING else value for key, value in row.items()
    }
    if row["tax_id"] not in MISSING:
        result["tax_id"] = re.sub(r"[^A-Z0-9]", "", row["tax_id"].upper())
    if row["sector"] not in MISSING:
        result["sector"] = " ".join(
            SECTOR_WORDS.get(word, word.capitalize())
            for word in row["sector"].lower().split()
        )
    if row["region"] not in MISSING:
        region = " ".join(row["region"].split()).title()
        result["region"] = REGION_ALIASES.get(region, region)

    result["employees"] = employees
    result["annual_revenue"] = float(revenue)
    result["requested_amount"] = float(row["requested_amount"])
    if row["annual_ebitda"] not in MISSING:
        result["annual_ebitda"] = float(row["annual_ebitda"])

    raw_date = row["incorporation_date"]
    if raw_date not in MISSING:
        parsed = (
            date.strptime(raw_date, "%d/%m/%Y")
            if "/" in raw_date
            else date.fromisoformat(raw_date)
        )
        result["incorporation_date"] = parsed.isoformat()
    return result


def generate(source: Path, output_dir: Path, version: str = VERSION) -> None:
    """Write eligible applications in ID order and hash the exact JSONL bytes."""
    applications: dict[str, Application] = {}
    with source.open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            application_id = row["application_id"]
            if application_id.endswith("-DUP") or application_id in applications:
                continue
            application = prepare_application(row)
            if application is not None:
                applications[application_id] = application

    output_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with (output_dir / "dataset.jsonl").open("wb") as file:
        for key in sorted(applications):
            line = json.dumps(
                applications[key],
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
            data = (line + "\n").encode("utf-8")
            file.write(data)
            digest.update(data)

    stats = {
        "version": version,
        "row_count": len(applications),
        "sha256": digest.hexdigest(),
    }
    (output_dir / "stats.json").write_text(
        json.dumps(stats, indent=2) + "\n", encoding="utf-8"
    )


def validate_name(value: str) -> str:
    """Keep the version and input filename within their parent directories."""
    if not value.strip() or value == ".." or Path(value).name != value:
        raise typer.BadParameter("Use a single name without a directory path.")
    return value


@app.command()
def main(
    version: Annotated[
        str,
        typer.Option(
            callback=validate_name, help="Dataset version and output folder name."
        ),
    ] = VERSION,
    data_dir: Annotated[
        Path,
        typer.Option(
            exists=True, file_okay=False, help="Base directory for input and output."
        ),
    ] = DATA_DIR,
    csv_filename: Annotated[
        str,
        typer.Option(
            callback=validate_name, help="Input CSV filename inside the data directory."
        ),
    ] = "raw_applications.csv",
) -> None:
    """Generate dataset.jsonl and stats.json under DATA_DIR/dataset/VERSION/."""
    source = data_dir / csv_filename
    if not source.is_file():
        raise typer.BadParameter(
            f"File not found: {source}", param_hint="--csv-filename"
        )
    generate(source, data_dir / "dataset" / version, version)


if __name__ == "__main__":
    app()
