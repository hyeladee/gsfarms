"""Named shapes for service inputs (architecture doc §1.3.3)."""

from decimal import Decimal
from typing import TypedDict


class DraftSaleChanges(TypedDict, total=False):
    customer_id: int
    channel: str
    discount: Decimal


class SaleItemChanges(TypedDict, total=False):
    quantity: int
    unit_price: Decimal
