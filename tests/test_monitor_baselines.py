"""Unit tests for offline model baseline high-risk share computation and storage."""

import hashlib
import json
from pathlib import Path
from uuid import uuid7

import pytest
from typer.testing import CliRunner

from src.monitoring.baselines import BaselineError, BaselineStore, build_baseline
from src.monitoring.baselines import app as baselines_cli


def _write_dataset(
    root: Path,
    *,
    version: str = "0.0.1",
    rows: list[dict[str, object]],
) -> Path:
    """Create a validated synthetic dataset directory with dataset.jsonl and stats.json."""
    dataset_dir = root / version
    dataset_dir.mkdir(parents=True, exist_ok=True)
    raw_bytes = ("\n".join(json.dumps(row) for row in rows) + "\n").encode("utf-8")
    (dataset_dir / "dataset.jsonl").write_bytes(raw_bytes)
    stats = {
        "version": version,
        "row_count": len(rows),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }
    (dataset_dir / "stats.json").write_text(json.dumps(stats), encoding="utf-8")
    return dataset_dir


def test_build_baseline_writes_immutable_file_and_returns_none_when_absent(
    tmp_path: Path,
) -> None:
    """Compute high-risk share offline, refuse overwrite, and return None for missing pairs."""
    rows = [
        {
            "application_id": "SYN-0000",
            "employees": 10,
            "annual_revenue": 1000000.0,
            "requested_amount": 100000.0,
        },
        {
            "application_id": "SYN-0001",
            "employees": 10,
            "annual_revenue": 1000000.0,
            "requested_amount": 300000.0,
        },
        {
            "application_id": "SYN-0002",
            "employees": 10,
            "annual_revenue": 1000000.0,
            "requested_amount": 50000.0,
        },
        {
            "application_id": "SYN-0003",
            "employees": 10,
            "annual_revenue": 200000.0,
            "requested_amount": 10000.0,
        },
    ]
    dataset_dir = _write_dataset(tmp_path / "datasets", version="0.0.1", rows=rows)
    profiles_dir = tmp_path / "profiles"
    model_version = uuid7()

    baseline_path = build_baseline(
        dataset_dir=dataset_dir,
        output_dir=profiles_dir,
        model_version=model_version,
        implementation="heuristic_v1",
        params={
            "revenue_per_employee_floor": "40000",
            "requested_to_revenue_ceiling": "0.20",
        },
    )
    assert baseline_path == profiles_dir / "baselines" / "0.0.1" / f"{model_version}.json"
    assert baseline_path.is_file()

    with pytest.raises(FileExistsError):
        build_baseline(
            dataset_dir=dataset_dir,
            output_dir=profiles_dir,
            model_version=model_version,
            implementation="heuristic_v1",
            params={
                "revenue_per_employee_floor": "40000",
                "requested_to_revenue_ceiling": "0.20",
            },
        )

    store = BaselineStore(profiles_dir)
    loaded = store.get("0.0.1", model_version)
    assert loaded is not None
    assert loaded.dataset_version == "0.0.1"
    assert loaded.model_version == str(model_version)
    assert loaded.dataset_row_count == 4
    # SYN-0001 (0.30 > 0.20) and SYN-0003 (20k/emp < 40k) are high_risk -> 2/4 = 0.5
    assert loaded.high_risk_count == 2
    assert loaded.high_risk_share == pytest.approx(0.5)

    # Absent pair returns None (unavailable), not an error.
    assert store.get("0.0.1", uuid7()) is None
    assert store.get("9.9.9", model_version) is None


def test_two_model_versions_on_same_dataset_have_distinct_baselines(
    tmp_path: Path,
) -> None:
    """Two model versions evaluated on one dataset retain distinct baseline shares."""
    rows = [
        {
            "application_id": "SYN-0000",
            "employees": 10,
            "annual_revenue": 1000000.0,
            "requested_amount": 100000.0,
        },
        {
            "application_id": "SYN-0001",
            "employees": 10,
            "annual_revenue": 1000000.0,
            "requested_amount": 160000.0,
        },
        {
            "application_id": "SYN-0002",
            "employees": 10,
            "annual_revenue": 1000000.0,
            "requested_amount": 180000.0,
        },
        {
            "application_id": "SYN-0003",
            "employees": 10,
            "annual_revenue": 1000000.0,
            "requested_amount": 190000.0,
        },
    ]
    dataset_dir = _write_dataset(tmp_path / "datasets", version="0.0.1", rows=rows)
    profiles_dir = tmp_path / "profiles"
    v_lenient = uuid7()
    v_strict = uuid7()

    build_baseline(
        dataset_dir=dataset_dir,
        output_dir=profiles_dir,
        model_version=v_lenient,
        implementation="src.scoring.heuristic.HeuristicRiskModel",
        params={
            "revenue_per_employee_floor": "40000",
            "requested_to_revenue_ceiling": "0.20",
        },
    )
    build_baseline(
        dataset_dir=dataset_dir,
        output_dir=profiles_dir,
        model_version=v_strict,
        implementation="src.scoring.heuristic.HeuristicRiskModel",
        params={
            "revenue_per_employee_floor": "40000",
            "requested_to_revenue_ceiling": "0.15",
        },
    )

    store = BaselineStore(profiles_dir)
    b_lenient = store.get("0.0.1", v_lenient)
    b_strict = store.get("0.0.1", v_strict)
    assert b_lenient is not None and b_strict is not None
    assert b_lenient.high_risk_count == 0
    assert b_lenient.high_risk_share == pytest.approx(0.0)
    assert b_strict.high_risk_count == 3
    assert b_strict.high_risk_share == pytest.approx(0.75)


def test_baseline_store_rejects_tampered_corrupt_or_invalid_identifiers(
    tmp_path: Path,
) -> None:
    """Raise BaselineError for tampered checksums, malformed JSON, or invalid versions."""
    rows = [
        {
            "application_id": "SYN-0000",
            "employees": 10,
            "annual_revenue": 1000000.0,
            "requested_amount": 100000.0,
        },
    ]
    dataset_dir = _write_dataset(tmp_path / "datasets", version="0.0.1", rows=rows)
    profiles_dir = tmp_path / "profiles"
    ver = uuid7()
    path = build_baseline(
        dataset_dir=dataset_dir,
        output_dir=profiles_dir,
        model_version=ver,
        implementation="heuristic_v1",
        params={
            "revenue_per_employee_floor": "40000",
            "requested_to_revenue_ceiling": "0.20",
        },
    )

    store = BaselineStore(profiles_dir)
    with pytest.raises(BaselineError, match="Invalid dataset version"):
        store.get("../0.0.1", ver)
    with pytest.raises(BaselineError, match="Invalid model version"):
        store.get("0.0.1", "not-a-uuid")

    # Tamper high_risk_share without updating checksum -> BaselineError.
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["high_risk_share"] = 0.5
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(BaselineError):
        BaselineStore(profiles_dir).get("0.0.1", ver)

    # Corrupted JSON -> BaselineError.
    path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(BaselineError, match="parse|JSON"):
        BaselineStore(profiles_dir).get("0.0.1", ver)


def test_baselines_cli_builds_from_seed_file_and_explicit_params(
    tmp_path: Path,
) -> None:
    """Invoke the offline baseline CLI with --model-version-file and explicit flags."""
    rows = [
        {
            "application_id": "SYN-0000",
            "employees": 10,
            "annual_revenue": 1000000.0,
            "requested_amount": 100000.0,
        },
        {
            "application_id": "SYN-0001",
            "employees": 10,
            "annual_revenue": 1000000.0,
            "requested_amount": 250000.0,
        },
    ]
    dataset_dir = _write_dataset(tmp_path / "datasets", version="0.0.1", rows=rows)
    profiles_dir = tmp_path / "profiles"
    seed_file = Path(__file__).resolve().parent.parent / "migrations/seed_data/model_versions.jsonl"
    runner = CliRunner()

    seed_res = runner.invoke(
        baselines_cli,
        [
            "--dataset-dir",
            str(dataset_dir),
            "--output-dir",
            str(profiles_dir),
            "--model-version-file",
            str(seed_file),
        ],
    )
    assert seed_res.exit_code == 0, seed_res.output
    seed_uuid = "01a28607-4fe5-7155-bc94-3bc911114feb"
    loaded = BaselineStore(profiles_dir).get("0.0.1", seed_uuid)
    assert loaded is not None
    assert loaded.high_risk_count == 1
    assert loaded.high_risk_share == pytest.approx(0.5)

    # Duplicate CLI run refuses overwrite.
    dup_res = runner.invoke(
        baselines_cli,
        [
            "--dataset-dir",
            str(dataset_dir),
            "--output-dir",
            str(profiles_dir),
            "--model-version-file",
            str(seed_file),
        ],
    )
    assert dup_res.exit_code != 0

    # Explicit params invocation for a second model version on same dataset.
    v2 = str(uuid7())
    explicit_res = runner.invoke(
        baselines_cli,
        [
            "--dataset-dir",
            str(dataset_dir),
            "--output-dir",
            str(profiles_dir),
            "--model-version",
            v2,
            "--implementation",
            "heuristic_v1",
            "--params-json",
            '{"revenue_per_employee_floor": "40000", "requested_to_revenue_ceiling": "0.30"}',
        ],
    )
    assert explicit_res.exit_code == 0, explicit_res.output
    loaded_v2 = BaselineStore(profiles_dir).get("0.0.1", v2)
    assert loaded_v2 is not None
    assert loaded_v2.high_risk_count == 0
    assert loaded_v2.high_risk_share == pytest.approx(0.0)


def test_committed_001_seeded_model_baseline_loads_as_measured_zero() -> None:
    """Validate committed baseline for seeded model version on dataset 0.0.1."""
    repo_root = Path(__file__).resolve().parent.parent
    seed_record = json.loads(
        (repo_root / "migrations/seed_data/model_versions.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    baseline = BaselineStore(repo_root / "profiles").get(
        seed_record["training_dataset_version"],
        seed_record["version"],
    )
    assert baseline is not None
    assert baseline.dataset_version == "0.0.1"
    assert baseline.model_version == "01a28607-4fe5-7155-bc94-3bc911114feb"
    assert baseline.dataset_row_count == 139
    assert (
        baseline.dataset_sha256
        == "e45e500c04097343309c0cffc113b7f8406e4d12c3ee29bfd1c2f888c39e7f40"
    )
    assert baseline.high_risk_count == 0
    assert baseline.high_risk_share == 0.0
