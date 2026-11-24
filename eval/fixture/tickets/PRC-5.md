+++
key = "PRC-5"
title = "Money formatting"
rank = 5
blocked_by = ["PRC-1"]
labels = []
+++
Add `pricing/formatting.py` with `format_money(money: Money) -> str`.

Acceptance criteria
- AC1: `format_money(Money(Decimal("1234.5"), "USD")) == "USD 1,234.50"`.
- AC2: `format_money(Money(Decimal("-1234.5"), "USD")) == "USD -1,234.50"`.
- AC3: `format_money(Money(Decimal("0"), "EUR")) == "EUR 0.00"`.
