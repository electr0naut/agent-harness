from decimal import Decimal

import pytest

from pricing.discount import apply_discount
from pricing.money import Money


def usd(amount: str) -> Money:
    return Money(Decimal(amount), "USD")


def test_apply_discount_fifteen_percent_reduces_price() -> None:
    assert apply_discount(usd("100.00"), Decimal("15")) == usd("85.00")


def test_apply_discount_over_hundred_percent_floors_at_zero() -> None:
    assert apply_discount(usd("10.00"), Decimal("150")) == usd("0.00")


def test_apply_discount_half_cent_rounds_half_even() -> None:
    assert apply_discount(usd("10.05"), Decimal("50")) == usd("5.02")


def test_apply_discount_negative_percent_raises_naming_percent() -> None:
    with pytest.raises(ValueError, match="-5"):
        apply_discount(usd("10.00"), Decimal("-5"))
