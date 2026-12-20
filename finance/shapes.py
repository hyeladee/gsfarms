"""Named shapes for service inputs (architecture doc §1.3.3)."""

import datetime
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
