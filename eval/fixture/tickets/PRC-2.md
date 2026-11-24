+++
key = "PRC-2"
title = "Price list lookup"
rank = 2
blocked_by = ["PRC-1"]
labels = []
+++
Add `pricing/pricelist.py` with `PriceList(items)`, built from `(sku, Money)` pairs, and an `UnknownSku` exception (a `KeyError`).

Acceptance criteria
- AC1: `PriceList([("SKU-1", Money(Decimal("9.99"), "USD"))]).price_for("SKU-1")` returns that Money.
- AC2: `price_for` with an unknown SKU raises `UnknownSku`; the message contains the SKU.
- AC3: Building a PriceList with the same SKU twice raises `ValueError`; the message contains the SKU.
- AC4: PriceList instances do not share prices: after building `PriceList([("SKU-A", p)])`, `PriceList([("SKU-B", p)]).price_for("SKU-A")` raises `UnknownSku`.
