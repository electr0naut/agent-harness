"""Human-readable money strings."""

from pricing.money import Money


def format_money(money: Money) -> str:
    """Return text such as 'USD -1,234.50': currency, sign, grouped digits, two decimals."""
    sign = "-" if money.amount < 0 else ""
    return f"{money.currency} {sign}{abs(money.amount):,.2f}"
