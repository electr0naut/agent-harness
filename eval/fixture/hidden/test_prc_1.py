from decimal import Decimal

import pytest

from pricing.money import CurrencyMismatch, Money


def test_money_same_currency_add_returns_sum() -> None:
    total = Money(Decimal("1.10"), "USD") + Money(Decimal("2.20"), "USD")
    assert total == Money(Decimal("3.30"), "USD")


def test_money_mixed_currency_add_raises_naming_both() -> None:
    with pytest.raises(CurrencyMismatch) as excinfo:
        Money(Decimal("1"), "USD") + Money(Decimal("1"), "EUR")
    assert "USD" in str(excinfo.value)
    assert "EUR" in str(excinfo.value)


def test_money_float_amount_raises_type_error() -> None:
    with pytest.raises(TypeError):
        Money(1.5, "USD")


def test_money_int_amount_is_accepted() -> None:
    assert Money(3, "USD").amount == Decimal("3.00")


def test_money_construction_rounds_half_even() -> None:
    assert Money(Decimal("2.665"), "USD").amount == Decimal("2.66")


def test_money_times_int_multiplies_amount() -> None:
    assert Money(Decimal("1.25"), "USD") * 3 == Money(Decimal("3.75"), "USD")
