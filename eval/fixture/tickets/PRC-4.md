+++
key = "PRC-4"
title = "Quantity tier pricing"
rank = 4
blocked_by = ["PRC-2", "PRC-3"]
labels = []
+++
Add `pricing/tiers.py` with `TierTable(sku_tiers)` and `line_total(table, sku, qty, percent=Decimal(0))`. `sku_tiers` maps a SKU to a list of `(min_qty, Money)` breaks.

Acceptance criteria
- AC1: With breaks `[(1, USD 10.00), (10, USD 9.00), (50, USD 8.00)]`, `unit_price("SKU-1", 10)` is USD 9.00 (a break applies from its min_qty, inclusive).
- AC2: With the same breaks, `unit_price("SKU-1", 9)` is USD 10.00.
- AC3: `line_total(table, "SKU-1", 12, percent=Decimal("10"))` is USD 97.20 (12 x 9.00 = 108.00, then 10% off via `apply_discount`).
- AC4: A quantity below 1 raises `ValueError`; the message contains the quantity.
- AC5: A SKU without tiers raises `UnknownSku` from `pricing.pricelist`.
