"""Named shapes for service inputs (architecture doc §1.3.3)."""

from typing import TypedDict


class ProductChanges(TypedDict, total=False):
    name: str
    sku: str | None
    is_active: bool
