"""Named shapes for service inputs (architecture doc §1.3.3)."""

import datetime
from dataclasses import dataclass
from typing import TypedDict


class ProductChanges(TypedDict, total=False):
    name: str
    sku: str | None
    is_active: bool


@dataclass(frozen=True)
class ProductInfo:
    """What other apps may know about a product (returned by farm.selectors)."""

    id: int
    name: str
    is_active: bool


@dataclass(frozen=True)
class BatchInfo:
    """What other apps may know about a batch (returned by farm.selectors)."""

    id: int
    product_id: int
    status: str  # PLANNED, ACTIVE, COMPLETED or CANCELLED
    start_date: datetime.date
