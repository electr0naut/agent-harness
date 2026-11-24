import pytest

from pricing.catalog import Product


def test_product_valid_sku_keeps_fields() -> None:
    product = Product(sku="SKU-1", name="Pen")
    assert (product.sku, product.name) == ("SKU-1", "Pen")


def test_product_blank_sku_raises_value_error() -> None:
    with pytest.raises(ValueError, match="blank"):
        Product(sku="  ", name="Pen")
