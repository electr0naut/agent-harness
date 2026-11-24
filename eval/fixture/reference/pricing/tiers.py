"""Quantity break pricing per SKU."""

from collections.abc import Mapping, Sequence
from decimal import Decimal

from pricing.discount import apply_discount
from pricing.money import Money
from pricing.pricelist import UnknownSku


class TierTable:
    """Unit prices per SKU that drop at quantity breaks."""

    def __init__(self, sku_tiers: Mapping[str, Sequence[tuple[int, Money]]]) -> None:
        self._tiers = {sku: sorted(breaks, key=lambda b: b[0]) for sku, breaks in sku_tiers.items()}

    def unit_price(self, sku: str, qty: int) -> Money:
        """Return the unit price for qty of sku from the highest break that applies."""
        if qty < 1:
            raise ValueError(f"Quantity must be at least 1, got {qty}")
        breaks = self._tiers.get(sku)
        if not breaks:
            raise UnknownSku(f"No tiers for SKU {sku}")
        price = breaks[0][1]
        for min_qty, tier_price in breaks:
            if qty >= min_qty:
                price = tier_price
        return price


def line_total(table: TierTable, sku: str, qty: int, percent: Decimal = Decimal(0)) -> Money:
    """Return unit price times qty for sku, with the percent discount applied to the total."""
    return apply_discount(table.unit_price(sku, qty) * qty, percent)
