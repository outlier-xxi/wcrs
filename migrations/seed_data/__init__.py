"""Read the JSONL snapshots shipped with the initial migrations."""

import json
from pathlib import Path


def read_rows(table: str, expected: int) -> list[dict]:
    """Fail the migration if a seed file is incomplete."""
    path = Path(__file__).with_name(f"{table}.jsonl")
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    if len(rows) != expected:
        raise ValueError(f"{path.name}: expected {expected} rows, found {len(rows)}")
    return rows
