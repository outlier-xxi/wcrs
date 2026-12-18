"""Tests for shared EUR money and currency validation helpers."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.api.errors import ApiError, ErrorCode
from src.api.money import (
    CurrencyCode,
    EurAmount,
    EurOutputAmount,
    PositiveEurAmount,
    format_eur_decimal,
    require_eur,
)
from src.api.schemas import StrictRequestModel


class _SignedMoneyPayload(StrictRequestModel):
    amount: EurAmount


class _PositiveMoneyPayload(StrictRequestModel):
    amount: PositiveEurAmount


class _CurrencyPayload(StrictRequestModel):
    currency: CurrencyCode


class _MoneyOutputPayload(StrictRequestModel):
    amount: EurOutputAmount


@pytest.mark.parametrize(
    ("raw", "expected_decimal", "expected_json"),
    [
        ("0", Decimal("0.00"), "0.00"),
        ("-0", Decimal("0.00"), "0.00"),
        ("-0.0", Decimal("0.00"), "0.00"),
        ("-0.00", Decimal("0.00"), "0.00"),
        ("0.00", Decimal("0.00"), "0.00"),
        ("1000", Decimal("1000.00"), "1000.00"),
        ("1000.5", Decimal("1000.50"), "1000.50"),
        ("1000.50", Decimal("1000.50"), "1000.50"),
        ("-500", Decimal("-500.00"), "-500.00"),
        ("-500.25", Decimal("-500.25"), "-500.25"),
        ("9999999999999999.99", Decimal("9999999999999999.99"), "9999999999999999.99"),
        (
            "-9999999999999999.99",
            Decimal("-9999999999999999.99"),
            "-9999999999999999.99",
        ),
    ],
)
def test_eur_amount_accepts_and_normalizes_finite_decimal_strings(
    raw: str,
    expected_decimal: Decimal,
    expected_json: str,
) -> None:
    """Valid signed EUR decimal strings normalize to 2 decimal places without sign on zero."""
    parsed = _SignedMoneyPayload.model_validate({"amount": raw})
    assert parsed.amount == expected_decimal
    assert parsed.amount.as_tuple().exponent == -2
    assert not parsed.amount.is_signed() or parsed.amount < 0
    assert parsed.model_dump(mode="json") == {"amount": expected_json}


@pytest.mark.parametrize(
    "invalid",
    [
        1000,
        1000.5,
        0,
        -50,
        True,
        False,
        None,
        "",
        " ",
        " 1000.00",
        "1000.00 ",
        "1 000.00",
        "+1000",
        "+1000.00",
        "1e5",
        "1E5",
        "1e-2",
        "1,000.00",
        "1_000.00",
        ".50",
        "100.",
        ".",
        "100.123",
        "0.000",
        "100.100",
        "12345678901234567",
        "12345678901234567.00",
        "-12345678901234567.00",
        "NaN",
        "Infinity",
        "-Infinity",
        "inf",
        "abc",
    ],
)
def test_eur_amount_rejects_numbers_separators_scientific_and_excess_precision(
    invalid: object,
) -> None:
    """Reject JSON numbers, booleans, separators, exponents, excess digits, and NaN/Inf."""
    with pytest.raises(ValidationError):
        _SignedMoneyPayload.model_validate({"amount": invalid})


def test_positive_eur_amount_enforces_strictly_positive() -> None:
    """PositiveEurAmount accepts > 0 and rejects zero/negative with greater_than gt=0."""
    parsed = _PositiveMoneyPayload.model_validate({"amount": "0.01"})
    assert parsed.amount == Decimal("0.01")
    assert parsed.model_dump(mode="json") == {"amount": "0.01"}

    for non_positive in ("0", "0.00", "-0.00", "-0.01", "-100"):
        with pytest.raises(ValidationError) as exc_info:
            _PositiveMoneyPayload.model_validate({"amount": non_positive})
        err = exc_info.value.errors()[0]
        assert err["type"] == "greater_than"
        assert err["ctx"] == {"gt": 0}


def test_eur_output_amount_formats_decimal_to_two_places() -> None:
    """Output serializer formats Decimal values from PostgreSQL to 2 decimal places."""
    assert format_eur_decimal(Decimal(1500000)) == "1500000.00"
    assert format_eur_decimal(Decimal("-0.00")) == "0.00"
    assert format_eur_decimal(Decimal("-250.5")) == "-250.50"

    dumped = _MoneyOutputPayload(amount=Decimal(1500000)).model_dump(mode="json")
    assert dumped == {"amount": "1500000.00"}


def test_require_eur_and_currency_code_validation() -> None:
    """Accept EUR, raise UNSUPPORTED_CURRENCY for non-EUR ISO codes, and validate format."""
    assert require_eur("EUR") == "EUR"
    assert _CurrencyPayload.model_validate({"currency": "EUR"}).currency == "EUR"

    for non_eur in ("USD", "GBP", "JPY"):
        assert _CurrencyPayload.model_validate({"currency": non_eur}).currency == non_eur
        with pytest.raises(ApiError) as exc_info:
            require_eur(non_eur)
        assert exc_info.value.code is ErrorCode.UNSUPPORTED_CURRENCY
        assert exc_info.value.http_status == 422

    for bad_format in ("", "US", "EURO", "eur", "123", "EUR\n"):
        with pytest.raises(ValidationError):
            _CurrencyPayload.model_validate({"currency": bad_format})
        with pytest.raises(ApiError) as exc_info:
            require_eur(bad_format)
        assert exc_info.value.code is ErrorCode.VALIDATION_ERROR
        assert exc_info.value.http_status == 422
