"""Shared EUR decimal-string validation, formatting, and currency checks."""

import re
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, PlainSerializer, WithJsonSchema
from pydantic_core import PydanticCustomError

from src.api.errors import ApiError, ErrorCode
from src.api.schemas import ErrorDetail

EUR_CURRENCY: Literal["EUR"] = "EUR"
_MONEY_SCALE = Decimal("0.01")
_MONEY_STR_RE = re.compile(r"^-?[0-9]{1,16}(?:\.[0-9]{1,2})?$")
_CURRENCY_CODE_RE = re.compile(r"^[A-Z]{3}$")


def format_eur_decimal(value: Decimal) -> str:
    """Normalize a Decimal to two fractional places with unsigned zero."""
    quantized = value.quantize(_MONEY_SCALE)
    if quantized == 0:
        quantized = Decimal("0.00")
    return f"{quantized:.2f}"


def parse_eur_decimal(value: object, *, positive: bool = False) -> Decimal:
    """Parse a finite EUR decimal string fitting NUMERIC(18, 2) without rounding."""
    if not isinstance(value, str):
        raise PydanticCustomError("decimal_type", "Value must be a decimal string.")
    if not _MONEY_STR_RE.fullmatch(value):
        raise PydanticCustomError(
            "decimal_parsing",
            "Value must be a finite decimal string with up to 16 integer digits and 2 fractional digits.",
        )
    quantized = Decimal(value).quantize(_MONEY_SCALE)
    if quantized == 0:
        quantized = Decimal("0.00")
    if positive and quantized <= 0:
        raise PydanticCustomError(
            "greater_than",
            "Value must be greater than zero.",
            {"gt": 0},
        )
    return quantized


def _parse_signed_eur(value: object) -> Decimal:
    """Parse a signed EUR decimal string for Pydantic field validation."""
    return parse_eur_decimal(value, positive=False)


def _parse_positive_eur(value: object) -> Decimal:
    """Parse a strictly positive EUR decimal string for Pydantic field validation."""
    return parse_eur_decimal(value, positive=True)


def require_eur(currency: str) -> Literal["EUR"]:
    """Validate ISO 4217 code format and enforce EUR-only support."""
    if not isinstance(currency, str) or not _CURRENCY_CODE_RE.fullmatch(currency):
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            details=[
                ErrorDetail(
                    field="currency",
                    code="INVALID_FORMAT",
                    message="Value does not match the required format.",
                )
            ],
        )
    if currency != EUR_CURRENCY:
        raise ApiError(ErrorCode.UNSUPPORTED_CURRENCY)
    return EUR_CURRENCY


EurAmount = Annotated[
    Decimal,
    BeforeValidator(_parse_signed_eur),
    PlainSerializer(format_eur_decimal, return_type=str),
    WithJsonSchema({"type": "string", "pattern": r"^-?[0-9]{1,16}(\.[0-9]{1,2})?$"}),
]

PositiveEurAmount = Annotated[
    Decimal,
    BeforeValidator(_parse_positive_eur),
    PlainSerializer(format_eur_decimal, return_type=str),
    WithJsonSchema({"type": "string", "pattern": r"^[0-9]{1,16}(\.[0-9]{1,2})?$"}),
]

EurOutputAmount = Annotated[
    Decimal,
    PlainSerializer(format_eur_decimal, return_type=str),
    WithJsonSchema({"type": "string", "pattern": r"^-?[0-9]{1,16}\.[0-9]{2}$"}),
]

CurrencyCode = Annotated[
    str,
    Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$"),
]
