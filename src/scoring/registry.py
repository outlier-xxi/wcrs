"""Packaged model implementation registry, canonical parameter hashing, and loader."""

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ValidationError

from src.scoring.contracts import HeuristicParams, ModelInput, ModelOutput, RiskModel
from src.scoring.heuristic import HeuristicRiskModel

HEURISTIC_V1_KEY = "heuristic_v1"
HEURISTIC_V1_QUALIFIED_NAME = "src.scoring.heuristic.HeuristicRiskModel"
HEURISTIC_V1_CODE_VERSION = "b096312b22570259027a8ee147d312bffec8d7ca"


class ModelRegistryError(Exception):
    """Base error for model implementation registration and loading failures."""


class UnsupportedModelImplementationError(ModelRegistryError):
    """Raised when an API caller requests an unknown or disallowed implementation."""


class IncompatibleModelImplementationError(ModelRegistryError):
    """Raised when a stored model version cannot be executed by this service release."""


class ModelIntegrityCheckFailedError(ModelRegistryError):
    """Raised when stored artifact metadata or digest verification fails."""


class InvalidModelParametersError(ModelRegistryError):
    """Raised when model parameters fail schema validation."""

    def __init__(self, validation_error: ValidationError) -> None:
        self.validation_error = validation_error
        super().__init__("Model parameters failed validation.")


class ModelLoadingFailedError(ModelRegistryError):
    """Raised when an unexpected error occurs while instantiating a model."""


class ModelSmokeTestFailedError(ModelRegistryError):
    """Raised when a model fails its smoke prediction check."""


SMOKE_TEST_INPUT = ModelInput(
    annual_revenue=Decimal("1500000.00"),
    employees=25,
    requested_amount=Decimal("250000.00"),
)


@dataclass(frozen=True)
class ModelImplementationSpec:
    """Packaged scoring implementation metadata bound into this service release."""

    key: str
    family: str
    qualified_name: str
    model_cls: type[RiskModel]
    params_schema: type[BaseModel]
    code_version: str


_IMPLEMENTATIONS: tuple[ModelImplementationSpec, ...] = (
    ModelImplementationSpec(
        key=HEURISTIC_V1_KEY,
        family="heuristic",
        qualified_name=HEURISTIC_V1_QUALIFIED_NAME,
        model_cls=HeuristicRiskModel,
        params_schema=HeuristicParams,
        code_version=HEURISTIC_V1_CODE_VERSION,
    ),
)

IMPLEMENTATIONS_BY_KEY: MappingProxyType[str, ModelImplementationSpec] = (
    MappingProxyType({spec.key: spec for spec in _IMPLEMENTATIONS})
)
IMPLEMENTATIONS_BY_QUALIFIED_NAME: MappingProxyType[str, ModelImplementationSpec] = (
    MappingProxyType({spec.qualified_name: spec for spec in _IMPLEMENTATIONS})
)


def get_implementation_by_key(key: str) -> ModelImplementationSpec:
    """Resolve an API implementation key to a packaged implementation spec."""
    spec = IMPLEMENTATIONS_BY_KEY.get(key)
    if spec is None:
        raise UnsupportedModelImplementationError(
            f"Unsupported model implementation key: {key!r}"
        )
    return spec


def get_implementation_by_qualified_name(
    qualified_name: str,
) -> ModelImplementationSpec:
    """Resolve a stored qualified class name to a packaged implementation spec."""
    spec = IMPLEMENTATIONS_BY_QUALIFIED_NAME.get(qualified_name)
    if spec is None:
        raise IncompatibleModelImplementationError(
            f"Incompatible model implementation: {qualified_name!r}"
        )
    return spec


def canonical_params_json(params: Mapping[str, Any]) -> str:
    """Serialize parameters as compact, key-sorted JSON preserving string decimals."""
    return json.dumps(params, sort_keys=True, separators=(",", ":"))


def compute_params_digest(params: Mapping[str, Any]) -> bytes:
    """Compute the SHA-256 digest of canonical compact key-sorted UTF-8 parameter JSON."""
    return hashlib.sha256(canonical_params_json(params).encode("utf-8")).digest()


def prepare_model_version_params(
    spec: ModelImplementationSpec,
    raw_params: Mapping[str, Any],
) -> tuple[dict[str, Any], bytes]:
    """Validate parameters and compute their stored JSONB representation and digest."""
    try:
        validated = spec.params_schema.model_validate(raw_params)
    except ValidationError as exc:
        raise InvalidModelParametersError(exc) from exc
    serialized = validated.model_dump(mode="json")
    return serialized, compute_params_digest(serialized)


def verify_and_load_model_version(
    *,
    implementation: str,
    code_version: str,
    params: object,
    artifact_hash: bytes | bytearray | memoryview,
    artifact_format: str = "json",
    artifact_uri: str | None = None,
) -> RiskModel:
    """Verify implementation compatibility, artifact integrity, and parameters, then load."""
    spec = get_implementation_by_qualified_name(implementation)
    if code_version != spec.code_version:
        raise IncompatibleModelImplementationError(
            "Stored code_version does not match the packaged implementation."
        )
    if artifact_format != "json" or artifact_uri is not None:
        raise ModelIntegrityCheckFailedError("Unsupported stored artifact format or URI.")
    if not isinstance(params, Mapping):
        raise ModelIntegrityCheckFailedError("Stored model parameters must be an object.")

    expected_digest = compute_params_digest(params)
    if not hmac.compare_digest(expected_digest, bytes(artifact_hash)):
        raise ModelIntegrityCheckFailedError("Stored artifact_hash mismatch.")

    try:
        validated = spec.params_schema.model_validate(params)
    except ValidationError as exc:
        raise InvalidModelParametersError(exc) from exc

    try:
        return spec.model_cls(validated)
    except Exception as exc:
        raise ModelLoadingFailedError("Model initialization failed.") from exc


def smoke_test_model(model: RiskModel) -> ModelOutput:
    """Run a deterministic smoke prediction and validate the output contract."""
    try:
        output = model.predict(SMOKE_TEST_INPUT)
    except Exception as exc:
        raise ModelSmokeTestFailedError("Model smoke prediction failed.") from exc
    if not isinstance(output, ModelOutput):
        raise ModelSmokeTestFailedError("Model smoke prediction returned invalid type.")
    try:
        return ModelOutput.model_validate(output.model_dump())
    except ValidationError as exc:
        raise ModelSmokeTestFailedError(
            "Model smoke prediction returned invalid output."
        ) from exc
