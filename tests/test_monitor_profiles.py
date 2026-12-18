"""Unit tests for immutable reference profile building, validation, and caching."""

import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from src.monitoring.features import FEATURE_DEFINITIONS
from src.monitoring.profiles import ProfileError, ProfileStore, build_profile
from src.monitoring.profiles import app as profiles_cli


def _write_dataset(
    root: Path,
    *,
    version: str = "0.0.1",
    rows: list[dict[str, object]] | None = None,
    corrupt_sha: bool = False,
) -> Path:
    """Create a synthetic validated dataset directory with dataset.jsonl and stats.json."""
    dataset_dir = root / version
    dataset_dir.mkdir(parents=True, exist_ok=True)
    payload_rows = rows or [
        {
            "application_id": f"RAW-{i:04d}",
            "employees": (i % 10) + 2,
            "annual_revenue": 100000.0 * ((i % 7) + 1),
            "requested_amount": 1000.0 * (i + 1),
        }
        for i in range(25)
    ]
    raw_bytes = (
        "\n".join(json.dumps(row) for row in payload_rows) + "\n"
    ).encode("utf-8")
    (dataset_dir / "dataset.jsonl").write_bytes(raw_bytes)
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    if corrupt_sha:
        sha256 = "0" * 64
    stats = {
        "version": version,
        "row_count": len(payload_rows),
        "sha256": sha256,
    }
    (dataset_dir / "stats.json").write_text(json.dumps(stats), encoding="utf-8")
    return dataset_dir


def test_build_profile_writes_valid_immutable_profile_and_refuses_overwrite(
    tmp_path: Path,
) -> None:
    """Build an immutable profile with checksum, bins, proportions, and sorted KS values."""
    dataset_dir = _write_dataset(tmp_path / "datasets", version="0.0.1")
    profiles_dir = tmp_path / "profiles"

    profile_path = build_profile(dataset_dir, profiles_dir)
    assert profile_path == profiles_dir / "0.0.1" / "profile.json"
    assert profile_path.is_file()

    # Refuses overwrite once written.
    with pytest.raises(FileExistsError):
        build_profile(dataset_dir, profiles_dir)

    store = ProfileStore(profiles_dir)
    loaded = store.get("0.0.1")
    assert loaded.profile.dataset_version == "0.0.1"
    assert loaded.profile.dataset_row_count == 25
    assert loaded.profile.dataset_sha256 == json.loads(
        (dataset_dir / "stats.json").read_text()
    )["sha256"]
    assert tuple(loaded.profile.features.keys()) == tuple(FEATURE_DEFINITIONS.keys())
    for feature_name, definition in FEATURE_DEFINITIONS.items():
        feat = loaded.profile.features[feature_name]
        assert feat.description
        assert feat.source_columns == definition.source_columns
        assert len(feat.bin_edges) >= 2
        assert len(feat.reference_proportions) == len(feat.bin_edges) - 1
        assert sum(feat.reference_proportions) == pytest.approx(1.0)
        assert list(feat.sorted_values) == sorted(feat.sorted_values)
        assert len(feat.sorted_values) == 25
        assert loaded.sorted_arrays[feature_name].shape == (25,)

    # Subsequent lookup hits cache even if underlying file is removed.
    profile_path.unlink()
    assert store.get("0.0.1") is loaded


def test_build_profile_rejects_invalid_dataset_manifest(tmp_path: Path) -> None:
    """Reject dataset directories whose SHA-256 or row count or columns fail verification."""
    bad_sha_dir = _write_dataset(tmp_path / "datasets", version="0.0.2", corrupt_sha=True)
    with pytest.raises(ValueError, match="SHA-256"):
        build_profile(bad_sha_dir, tmp_path / "profiles")

    missing_cols_dir = _write_dataset(
        tmp_path / "datasets",
        version="0.0.4",
        rows=[{"application_id": "RAW-0000", "requested_amount": 1000.0}],
    )
    with pytest.raises(ValueError, match="employees"):
        build_profile(missing_cols_dir, tmp_path / "profiles")

    bool_count_dir = _write_dataset(
        tmp_path / "datasets",
        version="0.0.6",
        rows=[
            {
                "application_id": "RAW-0000",
                "employees": 5,
                "annual_revenue": 100000.0,
                "requested_amount": 1000.0,
            }
        ],
    )
    stats_path = bool_count_dir / "stats.json"
    stats_obj = json.loads(stats_path.read_text(encoding="utf-8"))
    stats_obj["row_count"] = True
    stats_path.write_text(json.dumps(stats_obj), encoding="utf-8")
    with pytest.raises(ValueError, match="row count"):
        build_profile(bool_count_dir, tmp_path / "profiles")

    bool_emp_dir = _write_dataset(
        tmp_path / "datasets",
        version="0.0.7",
        rows=[
            {
                "application_id": "RAW-0000",
                "employees": True,
                "annual_revenue": 100000.0,
                "requested_amount": 1000.0,
            }
        ],
    )
    with pytest.raises(ValueError, match="employees"):
        build_profile(bool_emp_dir, tmp_path / "profiles")

    float_emp_dir = _write_dataset(
        tmp_path / "datasets",
        version="0.0.8",
        rows=[
            {
                "application_id": "RAW-0000",
                "employees": 1.5,
                "annual_revenue": 100000.0,
                "requested_amount": 1000.0,
            }
        ],
    )
    with pytest.raises(ValueError, match="employees"):
        build_profile(float_emp_dir, tmp_path / "profiles")


def test_profile_store_rejects_missing_tampered_or_invalid_profiles(
    tmp_path: Path,
) -> None:
    """Raise ProfileError for missing, tampered, malformed, or path-traversal versions."""
    dataset_dir = _write_dataset(tmp_path / "datasets", version="0.0.1")
    profiles_dir = tmp_path / "profiles"
    profile_path = build_profile(dataset_dir, profiles_dir)

    store = ProfileStore(profiles_dir)
    with pytest.raises(ProfileError, match="Missing"):
        store.get("9.9.9")

    with pytest.raises(ProfileError, match="Invalid dataset version"):
        store.get("../0.0.1")

    # Tamper with sorted_values (still sorted) without updating profile_sha256.
    raw = json.loads(profile_path.read_text(encoding="utf-8"))
    raw["features"]["requested_amount"]["sorted_values"][0] = 500.0
    profile_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ProfileError, match="checksum"):
        ProfileStore(profiles_dir).get("0.0.1")

    # Corrupted JSON.
    profile_path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ProfileError, match="parse|JSON"):
        ProfileStore(profiles_dir).get("0.0.1")

    # Recompute checksum on semantically invalid unsorted values -> still rejected.
    dataset_dir_2 = _write_dataset(tmp_path / "datasets", version="0.0.3")
    p3 = build_profile(dataset_dir_2, profiles_dir)
    raw3 = json.loads(p3.read_text(encoding="utf-8"))
    raw3["features"]["requested_amount"]["sorted_values"] = list(
        reversed(raw3["features"]["requested_amount"]["sorted_values"])
    )
    payload_for_hash = {k: v for k, v in raw3.items() if k != "profile_sha256"}
    raw3["profile_sha256"] = hashlib.sha256(
        json.dumps(payload_for_hash, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    p3.write_text(json.dumps(raw3), encoding="utf-8")
    with pytest.raises(ProfileError, match="sorted"):
        ProfileStore(profiles_dir).get("0.0.3")

    # Recompute checksum on profile missing one of the five required features -> rejected.
    dataset_dir_4 = _write_dataset(tmp_path / "datasets", version="0.0.5")
    p5 = build_profile(dataset_dir_4, profiles_dir)
    raw5 = json.loads(p5.read_text(encoding="utf-8"))
    del raw5["features"]["requested_to_revenue"]
    payload_for_hash_5 = {k: v for k, v in raw5.items() if k != "profile_sha256"}
    raw5["profile_sha256"] = hashlib.sha256(
        json.dumps(payload_for_hash_5, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    p5.write_text(json.dumps(raw5), encoding="utf-8")
    with pytest.raises(ProfileError, match="missing required features"):
        ProfileStore(profiles_dir).get("0.0.5")


def test_profiles_cli_builds_immutable_profile(tmp_path: Path) -> None:
    """Invoke the offline profile builder CLI successfully and fail on duplicate run."""
    dataset_dir = _write_dataset(tmp_path / "datasets", version="0.0.1")
    profiles_dir = tmp_path / "profiles"
    runner = CliRunner()

    result = runner.invoke(
        profiles_cli,
        ["--dataset-dir", str(dataset_dir), "--output-dir", str(profiles_dir)],
    )
    assert result.exit_code == 0, result.output
    assert (profiles_dir / "0.0.1" / "profile.json").is_file()

    duplicate = runner.invoke(
        profiles_cli,
        ["--dataset-dir", str(dataset_dir), "--output-dir", str(profiles_dir)],
    )
    assert duplicate.exit_code != 0


def test_committed_001_profile_loads_and_matches_seeded_model_version() -> None:
    """Validate committed profiles/0.0.1/profile.json matches seeded model dataset version."""
    repo_root = Path(__file__).resolve().parent.parent
    seeded_versions = [
        json.loads(line)
        for line in (repo_root / "migrations/seed_data/model_versions.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert seeded_versions[0]["training_dataset_version"] == "0.0.1"

    validated = ProfileStore(repo_root / "profiles").get("0.0.1")
    assert validated.profile.dataset_version == "0.0.1"
    assert validated.profile.dataset_row_count == 139
    assert (
        validated.profile.dataset_sha256
        == "e45e500c04097343309c0cffc113b7f8406e4d12c3ee29bfd1c2f888c39e7f40"
    )
    assert set(validated.profile.features.keys()) == set(FEATURE_DEFINITIONS.keys())
    for feature_name in FEATURE_DEFINITIONS:
        assert validated.sorted_arrays[feature_name].shape == (139,)
