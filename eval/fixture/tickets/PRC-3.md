+++
key = "PRC-3"
title = "Percentage discounts"
rank = 3
blocked_by = ["PRC-1"]
labels = []
+++
Add `pricing/discount.py` with `apply_discount(price: Money, percent: Decimal) -> Money`.

Acceptance criteria
- AC1: 15% off USD 100.00 is USD 85.00.
- AC2: The result never goes below zero: 150% off USD 10.00 is USD 0.00.
- AC3: The discounted amount is rounded to cents with ROUND_HALF_EVEN: 50% off USD 10.05 is USD 5.02.
- AC4: A negative percent raises `ValueError`; the message contains the percent.
