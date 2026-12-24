"""Named shapes for service inputs (architecture doc §1.3.3)."""

import datetime
from dataclasses import dataclass
from decimal import Decimal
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


@dataclass(frozen=True)
class BatchFigures:
    """
    The derived figures of one batch (§5.2), for a list screen. Returned in
    bulk by farm.selectors.batch_figures().
    """

    batch_id: int
    live_quantity: int
    quarantined_quantity: int
    available_quantity: int
    mortality_rate: Decimal  # a fraction such as 0.0125, to 4 decimal places


@dataclass(frozen=True)
class QuarantineTotals:
    """The reporting totals of a batch's quarantine events (§5.2)."""

    total_quarantined: int  # START minus VOID
    total_released: int
    total_died_in_quarantine: int
