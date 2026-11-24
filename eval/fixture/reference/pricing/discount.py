"""Percentage discounts on money values."""

from decimal import ROUND_HALF_EVEN, Decimal

from pricing.money import CENT, Money

HUNDRED = Decimal(100)


def apply_discount(price: Money, percent: Decimal) -> Money:
    """Return price reduced by percent, never below zero, rounded half-even to cents."""
    if percent < 0:
        raise ValueError(f"Discount percent must not be negative, got {percent}")
    discounted = price.amount * (HUNDRED - percent) / HUNDRED
    discounted = max(discounted, Decimal(0))
    return Money(discounted.quantize(CENT, rounding=ROUND_HALF_EVEN), price.currency)
