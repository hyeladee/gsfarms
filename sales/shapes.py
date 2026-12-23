"""Named shapes for service inputs (architecture doc §1.3.3)."""

import datetime
from dataclasses import dataclass
from decimal import Decimal
from typing import TypedDict


class DraftSaleChanges(TypedDict, total=False):
    customer_id: int
    channel: str
    discount: Decimal


class SaleItemChanges(TypedDict, total=False):
    quantity: int
    unit_price: Decimal


@dataclass(frozen=True)
class SaleInfo:
    """What other apps may know about a sale (returned by sales.selectors)."""

    id: int
    customer_id: int
    status: str  # DRAFT, CONFIRMED or CANCELLED
    date: datetime.date | None  # empty until the sale is confirmed


@dataclass(frozen=True)
class OpeningBalanceInfo:
    """What other apps may know about a customer's opening balance."""

    id: int
    customer_id: int
    status: str  # POSTED or VOIDED
    date: datetime.date


@dataclass(frozen=True)
class ReturnLine:
    """Birds coming back from one line of a sale (input of record_return)."""

    sale_item_id: int
    quantity: int
