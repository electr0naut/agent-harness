+++
key = "PRC-1"
title = "Money value type"
rank = 1
blocked_by = []
labels = []
+++
Add `pricing/money.py` with an immutable `Money(amount, currency)` value type and a `CurrencyMismatch` exception.

Acceptance criteria
- AC1: `Money(Decimal("1.10"), "USD") + Money(Decimal("2.20"), "USD") == Money(Decimal("3.30"), "USD")`.
- AC2: Adding Money values in different currencies raises `CurrencyMismatch`; the message names both currencies.
- AC3: A float amount raises `TypeError`; `Decimal` and `int` amounts are accepted (`Money(3, "USD").amount == Decimal("3.00")`).
- AC4: Amounts are rounded to 2 decimal places with ROUND_HALF_EVEN on construction: `Money(Decimal("2.665"), "USD").amount == Decimal("2.66")`.
- AC5: `Money(Decimal("1.25"), "USD") * 3 == Money(Decimal("3.75"), "USD")`.
