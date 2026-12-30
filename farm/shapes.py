"""Named shapes for service inputs (architecture doc §1.3.3)."""

import datetime
from dataclasses import dataclass
from decimal import Decimal
from typing import TypedDict

from django.db.models import TextChoices


class ProductChanges(TypedDict, total=False):
    name: str
    sku: str | None
    is_active: bool


class BatchChanges(TypedDict, total=False):
    """The fields update_batch may change. Status has its own service."""

    product_id: int
    code: str
    start_date: datetime.date
    notes: str | None
    expected_quantity: int | None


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
    birds_placed: int  # PLACEMENT minus PLACEMENT_REVERSAL (§5.2)


@dataclass(frozen=True)
class QuarantineTotals:
    """The reporting totals of a batch's quarantine events (§5.2)."""

    total_quarantined: int  # START minus VOID
    total_released: int
    total_died_in_quarantine: int


# --- Fixed lists, defined once (step 26c2) -------------------------------------
# The model uses these classes for its own choices, and the screens import them
# from here, so no list is written twice and no screen reads a model. The values
# and labels are stored in the database and in migrations: change them with care.


class BatchStatus(TextChoices):
    PLANNED = "PLANNED", "Planned"
    ACTIVE = "ACTIVE", "Active"
    COMPLETED = "COMPLETED", "Completed"
    CANCELLED = "CANCELLED", "Cancelled"


class BirdMovementType(TextChoices):
    PLACEMENT = "PLACEMENT", "Birds placed"
    SALE = "SALE", "Sale"
    SALE_REVERSAL = "SALE_REVERSAL", "Sale reversal"
    RETURN = "RETURN", "Return"
    RETURN_REVERSAL = "RETURN_REVERSAL", "Return reversal"
    MORTALITY = "MORTALITY", "Mortality"
    MORTALITY_REVERSAL = "MORTALITY_REVERSAL", "Mortality reversal"
    PLACEMENT_REVERSAL = "PLACEMENT_REVERSAL", "Placement voided"
    ADJUSTMENT = "ADJUSTMENT", "Adjustment"


class CauseCategory(TextChoices):
    DISEASE = "DISEASE", "Disease"
    HEAT = "HEAT", "Heat"
    INJURY = "INJURY", "Injury"
    UNKNOWN = "UNKNOWN", "Unknown"
    OTHER = "OTHER", "Other"


class QuarantineEventType(TextChoices):
    START = "START", "Start"
    RELEASE = "RELEASE", "Release"
    DIED = "DIED", "Died"
    DIED_REVERSAL = "DIED_REVERSAL", "Death voided"
    VOID = "VOID", "Void"


BATCH_STATUS_CHOICES = tuple(BatchStatus.choices)
CAUSE_CATEGORY_CHOICES = tuple(CauseCategory.choices)
# A new batch may start in only these two (create_batch refuses the others).
NEW_BATCH_STATUS_CHOICES: tuple[tuple[str, str], ...] = (
    (BatchStatus.ACTIVE.value, "Active (already started)"),
    (BatchStatus.PLANNED.value, "Planned (starts later)"),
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
    expected_quantity: int | None
    status: str


@dataclass(frozen=True)
class BatchDetail:
    id: int
    code: str
    product_id: int
    product_name: str
    start_date: datetime.date
    expected_quantity: int | None
    status: str
    notes: str
    created_at: datetime.datetime
    starts_later: bool  # the start date is still in the future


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
    is_reversed: bool = False  # a PLACEMENT that has been voided

    @property
    def can_be_voided(self) -> bool:
        """A placement that is still standing (the service makes the final call)."""
        return self.type == BirdMovementType.PLACEMENT and not self.is_reversed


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
    is_voided: bool
    void_reason: str
    from_quarantine: bool
    created_by: str
