from decimal import Decimal

import pytest

from pricing.money import Money
from pricing.pricelist import UnknownSku
from pricing.tiers import TierTable, line_total


def usd(amount: str) -> Money:
    return Money(Decimal(amount), "USD")


TABLE = TierTable({"SKU-1": [(1, usd("10.00")), (10, usd("9.00")), (50, usd("8.00"))]})


def test_unit_price_at_break_uses_that_break() -> None:
    assert TABLE.unit_price("SKU-1", 10) == usd("9.00")


def test_unit_price_below_break_uses_previous_break() -> None:
    assert TABLE.unit_price("SKU-1", 9) == usd("10.00")


def test_line_total_applies_discount_to_total() -> None:
    assert line_total(TABLE, "SKU-1", 12, percent=Decimal("10")) == usd("97.20")


def test_unit_price_quantity_below_one_raises_naming_quantity() -> None:
    with pytest.raises(ValueError, match="0"):
        TABLE.unit_price("SKU-1", 0)


def test_unit_price_sku_without_tiers_raises_unknown_sku() -> None:
    with pytest.raises(UnknownSku):
        TABLE.unit_price("SKU-404", 1)
