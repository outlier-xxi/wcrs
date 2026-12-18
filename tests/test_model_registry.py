"""Tests for the model implementation registry, canonical hashing, and loader."""

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from src.scoring.contracts import HeuristicParams, ModelInput, ModelOutput
from src.scoring.heuristic import HeuristicRiskModel
from src.scoring.registry import (
    HEURISTIC_V1_CODE_VERSION,
    HEURISTIC_V1_KEY,
    HEURISTIC_V1_QUALIFIED_NAME,
    IncompatibleModelImplementationError,
    InvalidModelParametersError,
    ModelIntegrityCheckFailedError,
    ModelSmokeTestFailedError,
    UnsupportedModelImplementationError,
    compute_params_digest,
    get_implementation_by_key,
    prepare_model_version_params,
    smoke_test_model,
    verify_and_load_model_version,
)

SEED_FILE = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "seed_data"
    / "model_versions.jsonl"
)


def test_heuristic_v1_registration_metadata_matches_seed() -> None:
    """heuristic_v1 maps to HeuristicRiskModel, HeuristicParams, and the seed Git SHA."""
    seed_record = json.loads(SEED_FILE.read_text(encoding="utf-8").splitlines()[0])

    spec = get_implementation_by_key("heuristic_v1")
    assert spec.key == HEURISTIC_V1_KEY
    assert spec.family == "heuristic"
    assert spec.qualified_name == HEURISTIC_V1_QUALIFIED_NAME
    assert spec.qualified_name == seed_record["implementation"]
    assert spec.model_cls is HeuristicRiskModel
    assert spec.params_schema is HeuristicParams
    assert spec.code_version == HEURISTIC_V1_CODE_VERSION
    assert spec.code_version == seed_record["code_version"]


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "   ",
        "heuristic_v2",
        "src.scoring.heuristic.HeuristicRiskModel",
        "os.system",
        "builtins.eval",
    ],
)
def test_unknown_or_arbitrary_implementation_key_is_rejected(bad_key: str) -> None:
    """Reject unknown keys and arbitrary Python import paths."""
    with pytest.raises(UnsupportedModelImplementationError):
        get_implementation_by_key(bad_key)


def test_prepare_params_preserves_decimal_strings_and_computes_sha256() -> None:
    """Preserve '0.20' verbatim and compute compact key-sorted UTF-8 SHA-256."""
    spec = get_implementation_by_key("heuristic_v1")
    raw_params = {
        "revenue_per_employee_floor": "40000",
        "requested_to_revenue_ceiling": "0.20",
    }
    serialized, digest = prepare_model_version_params(spec, raw_params)

    assert serialized == {
        "revenue_per_employee_floor": "40000",
        "requested_to_revenue_ceiling": "0.20",
    }
    assert serialized["requested_to_revenue_ceiling"] == "0.20"

    expected_canonical = (
        '{"requested_to_revenue_ceiling":"0.20","revenue_per_employee_floor":"40000"}'
    )
    assert digest == hashlib.sha256(expected_canonical.encode("utf-8")).digest()
    assert len(digest) == 32


@pytest.mark.parametrize(
    "bad_params",
    [
        {},
        {"revenue_per_employee_floor": "40000"},
        {
            "revenue_per_employee_floor": "40000",
            "requested_to_revenue_ceiling": "0.20",
            "extra": "1",
        },
        {
            "revenue_per_employee_floor": "0",
            "requested_to_revenue_ceiling": "0.20",
        },
        {
            "revenue_per_employee_floor": "-100",
            "requested_to_revenue_ceiling": "0.20",
        },
        {
            "revenue_per_employee_floor": "40000",
            "requested_to_revenue_ceiling": "NaN",
        },
        {
            "revenue_per_employee_floor": "40000",
            "requested_to_revenue_ceiling": "Infinity",
        },
        {
            "revenue_per_employee_floor": True,
            "requested_to_revenue_ceiling": "0.20",
        },
    ],
)
def test_prepare_params_rejects_invalid_parameters(bad_params: dict[str, object]) -> None:
    """Reject invalid, missing, extra, non-positive, or non-finite parameters."""
    spec = get_implementation_by_key("heuristic_v1")
    with pytest.raises(InvalidModelParametersError) as exc_info:
        prepare_model_version_params(spec, bad_params)
    assert exc_info.value.validation_error.errors()


def test_verify_and_load_seeded_model_version_round_trip() -> None:
    """Load seeded parameters including '0.20' and produce expected predictions."""
    seed_record = json.loads(SEED_FILE.read_text(encoding="utf-8").splitlines()[0])
    seed_digest = compute_params_digest(seed_record["params"])

    model = verify_and_load_model_version(
        implementation=seed_record["implementation"],
        code_version=seed_record["code_version"],
        params=seed_record["params"],
        artifact_hash=memoryview(seed_digest),
        artifact_format=seed_record["artifact_format"],
        artifact_uri=None,
    )
    assert isinstance(model, HeuristicRiskModel)
    assert model.params.revenue_per_employee_floor == Decimal(40000)
    assert model.params.requested_to_revenue_ceiling == Decimal("0.20")

    low = model.predict(
        ModelInput(
            annual_revenue=Decimal("1500000.00"),
            employees=25,
            requested_amount=Decimal("250000.00"),
        )
    )
    assert low.risk_label == "low_risk"
    assert low.risk_score is None


def test_verify_and_load_rejects_incompatible_implementation_or_sha() -> None:
    """Reject unregistered implementation classes and mismatched code_version SHAs."""
    params = {
        "revenue_per_employee_floor": "40000",
        "requested_to_revenue_ceiling": "0.20",
    }
    digest = compute_params_digest(params)

    with pytest.raises(IncompatibleModelImplementationError):
        verify_and_load_model_version(
            implementation="src.scoring.future.GradientBoostedModel",
            code_version=HEURISTIC_V1_CODE_VERSION,
            params=params,
            artifact_hash=digest,
        )

    with pytest.raises(IncompatibleModelImplementationError):
        verify_and_load_model_version(
            implementation=HEURISTIC_V1_QUALIFIED_NAME,
            code_version="0000000000000000000000000000000000000000",
            params=params,
            artifact_hash=digest,
        )


def test_verify_and_load_rejects_mismatched_digest_and_rewritten_decimals() -> None:
    """Fail integrity check if artifact_hash mismatches or '0.20' is rewritten to '0.2'."""
    original_params = {
        "revenue_per_employee_floor": "40000",
        "requested_to_revenue_ceiling": "0.20",
    }
    original_digest = compute_params_digest(original_params)

    with pytest.raises(ModelIntegrityCheckFailedError):
        verify_and_load_model_version(
            implementation=HEURISTIC_V1_QUALIFIED_NAME,
            code_version=HEURISTIC_V1_CODE_VERSION,
            params=original_params,
            artifact_hash=b"\x00" * 32,
        )

    rewritten_params = {
        "revenue_per_employee_floor": "40000",
        "requested_to_revenue_ceiling": "0.2",
    }
    with pytest.raises(ModelIntegrityCheckFailedError):
        verify_and_load_model_version(
            implementation=HEURISTIC_V1_QUALIFIED_NAME,
            code_version=HEURISTIC_V1_CODE_VERSION,
            params=rewritten_params,
            artifact_hash=original_digest,
        )

    with pytest.raises(ModelIntegrityCheckFailedError):
        verify_and_load_model_version(
            implementation=HEURISTIC_V1_QUALIFIED_NAME,
            code_version=HEURISTIC_V1_CODE_VERSION,
            params=original_params,
            artifact_hash=original_digest,
            artifact_format="pickle",
        )


def test_verify_and_load_rejects_invalid_stored_params_even_with_valid_digest() -> None:
    """Fail parameter validation when stored JSONB params violate HeuristicParams."""
    bad_params = {
        "revenue_per_employee_floor": "0",
        "requested_to_revenue_ceiling": "0.20",
    }
    bad_digest = compute_params_digest(bad_params)

    with pytest.raises(InvalidModelParametersError):
        verify_and_load_model_version(
            implementation=HEURISTIC_V1_QUALIFIED_NAME,
            code_version=HEURISTIC_V1_CODE_VERSION,
            params=bad_params,
            artifact_hash=bad_digest,
        )


def test_smoke_test_model_accepts_valid_heuristic_and_rejects_broken_models() -> None:
    """Smoke prediction passes for valid models and fails on exceptions or bad outputs."""
    valid_model = HeuristicRiskModel(
        HeuristicParams(
            revenue_per_employee_floor=Decimal(40000),
            requested_to_revenue_ceiling=Decimal("0.20"),
        )
    )
    output = smoke_test_model(valid_model)
    assert output.risk_label in {"low_risk", "high_risk"}

    class RaisingModel:
        def predict(self, features: ModelInput) -> ModelOutput:
            raise RuntimeError("boom")

    class WrongTypeModel:
        def predict(self, features: ModelInput) -> ModelOutput:
            return {"risk_label": "low_risk"}  # type: ignore[return-value]

    class InvalidOutputModel:
        def predict(self, features: ModelInput) -> ModelOutput:
            return ModelOutput.model_construct(
                risk_label="unknown", risk_score=float("nan")
            )

    for broken in (RaisingModel(), WrongTypeModel(), InvalidOutputModel()):
        with pytest.raises(ModelSmokeTestFailedError):
            smoke_test_model(broken)
