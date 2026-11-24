from decimal import Decimal

import pytest

from pricing.money import Money
from pricing.pricelist import PriceList, UnknownSku

PEN = Money(Decimal("9.99"), "USD")


def test_pricelist_known_sku_returns_price() -> None:
    assert PriceList([("SKU-1", PEN)]).price_for("SKU-1") == PEN


def test_pricelist_unknown_sku_raises_naming_sku() -> None:
    with pytest.raises(UnknownSku, match="SKU-404"):
        PriceList([("SKU-1", PEN)]).price_for("SKU-404")


def test_pricelist_duplicate_sku_raises_naming_sku() -> None:
    with pytest.raises(ValueError, match="SKU-9"):
        PriceList([("SKU-9", PEN), ("SKU-9", PEN)])


def test_pricelist_instances_do_not_share_prices() -> None:
    PriceList([("SKU-A", PEN)])
    with pytest.raises(UnknownSku):
        PriceList([("SKU-B", PEN)]).price_for("SKU-A")
