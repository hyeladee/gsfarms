"""Named shapes for service inputs (architecture doc §1.3.3)."""

import datetime
from dataclasses import dataclass
from decimal import Decimal
from typing import TypedDict


class AccountChanges(TypedDict, total=False):
    """
    Every key is optional: a key left out is not changed. `type` is not here,
    because an account's type never changes.
    """

    name: str
    is_active: bool
    opening_balance: Decimal
    opening_date: datetime.date


@dataclass(frozen=True)
class SalePaymentTotals:
    """Money received and paid back on one sale (§6.2), POSTED payments only."""

    paid: Decimal
    refunded: Decimal


@dataclass(frozen=True)
class PaymentDate:
    """Where and when one payment was made, for the integrity check of `sales`."""

    payment_id: int
    sale_id: int | None
    opening_balance_id: int | None
    date: datetime.date
