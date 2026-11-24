"""Look up prices by SKU."""

from collections.abc import Iterable

from pricing.money import Money


class UnknownSku(KeyError):
    """Raised when a SKU has no price."""


class PriceList:
    """Prices keyed by SKU, built once from (sku, price) pairs."""

    def __init__(self, items: Iterable[tuple[str, Money]]) -> None:
        self._prices: dict[str, Money] = {}
        for sku, price in items:
            if sku in self._prices:
                raise ValueError(f"Duplicate SKU in price list: {sku}")
            self._prices[sku] = price

    def price_for(self, sku: str) -> Money:
        """Return the price for sku."""
        try:
            return self._prices[sku]
        except KeyError:
            raise UnknownSku(f"No price for SKU {sku}") from None
