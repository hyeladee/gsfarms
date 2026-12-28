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


# --- Fixed lists a screen needs, so it never reads the model (step 26c2) ---------
# A test keeps these equal to the model's own choices.

BATCH_STATUS_CHOICES: tuple[tuple[str, str], ...] = (
    ("PLANNED", "Planned"),
    ("ACTIVE", "Active"),
    ("COMPLETED", "Completed"),
    ("CANCELLED", "Cancelled"),
)
# A new batch may start in only these two (create_batch refuses the others).
NEW_BATCH_STATUS_CHOICES: tuple[tuple[str, str], ...] = (
    ("ACTIVE", "Active (already started)"),
    ("PLANNED", "Planned (starts later)"),
)
CAUSE_CATEGORY_CHOICES: tuple[tuple[str, str], ...] = (
    ("DISEASE", "Disease"),
    ("HEAT", "Heat"),
    ("INJURY", "Injury"),
    ("UNKNOWN", "Unknown"),
    ("OTHER", "Other"),
)


# --- Shapes for the screens (step 26c) ----------------------------------------


@dataclass(frozen=True)
class ProductRow:
    id: int
    name: str
    sku: str | None
    is_active: bool


@dataclass(frozen=True)
class ProductDetail:
    id: int
    name: str
    sku: str | None
    is_active: bool
    created_at: datetime.datetime


@dataclass(frozen=True)
class ProductChoice:
    """One line of a "which product?" picker: active products only."""

    id: int
    name: str


@dataclass(frozen=True)
class BatchRow:
    id: int
    code: str
    product_id: int
    product_name: str
    start_date: datetime.date
    initial_quantity: int
    status: str


@dataclass(frozen=True)
class BatchDetail:
    id: int
    code: str
    product_id: int
    product_name: str
    start_date: datetime.date
    initial_quantity: int
    status: str
    notes: str
    created_at: datetime.datetime


@dataclass(frozen=True)
class MovementRow:
    """One line of the bird-movement ledger of a batch."""

    id: int
    date: datetime.date
    type: str  # BirdMovement.Type value, for example SALE or ADJUSTMENT
    type_label: str
    quantity: int  # signed
    notes: str
    created_by: str  # the user's name


@dataclass(frozen=True)
class QuarantineIncident:
    """One quarantine incident (a START event) and where its birds went (§5.1)."""

    id: int
    batch_id: int
    date: datetime.date
    quantity: int
    reason: str
    remaining: int  # still in quarantine (§5.2)
    released: int
    died: int
    voided: int  # taken out because the incident was recorded by mistake
    from_return: bool  # started by a customer return, not by hand


@dataclass(frozen=True)
class MortalityRow:
    id: int
    date: datetime.date
    quantity: int
    cause: str
    cause_category: str
    cause_category_label: str
    batch_id: int
    status: str  # POSTED or VOIDED
    void_reason: str
    from_quarantine: bool
    created_by: str
