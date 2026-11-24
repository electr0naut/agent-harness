"""Product catalogue records."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Product:
    """A sellable product identified by its SKU."""

    sku: str
    name: str

    def __post_init__(self) -> None:
        if not self.sku.strip():
            raise ValueError(f"Product SKU must not be blank, got {self.sku!r}")
