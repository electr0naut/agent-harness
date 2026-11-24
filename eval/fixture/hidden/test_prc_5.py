from decimal import Decimal

from pricing.formatting import format_money
from pricing.money import Money


def test_format_money_positive_groups_thousands() -> None:
    assert format_money(Money(Decimal("1234.5"), "USD")) == "USD 1,234.50"


def test_format_money_negative_keeps_sign() -> None:
    assert format_money(Money(Decimal("-1234.5"), "USD")) == "USD -1,234.50"


def test_format_money_zero_shows_two_decimals() -> None:
    assert format_money(Money(Decimal("0"), "EUR")) == "EUR 0.00"
