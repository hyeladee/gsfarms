"""Named shapes for service inputs (architecture doc §1.3.3)."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TypedDict


@dataclass(frozen=True)
class CustomerData:
    name: str
    phone: str | None = None
    email: str | None = None
    address: str = ""
    notes: str = ""


class CustomerChanges(TypedDict, total=False):
    name: str
    phone: str | None
    email: str | None
    address: str
    notes: str


@dataclass(frozen=True)
class CustomerFigures:
    """The derived figures of one customer (§4.2), for a list or detail screen."""

    customer_id: int
    total_purchases: Decimal  # value of CONFIRMED sales after refunds and adjustments
    total_paid: Decimal  # money received minus money refunded on those sales
    sales_balance: Decimal  # total_purchases - total_paid
    opening_owed: Decimal  # POSTED opening balances
    opening_paid: Decimal
    opening_balance: Decimal  # opening_owed - opening_paid
    outstanding_balance: Decimal  # sales_balance + opening_balance


@dataclass(frozen=True)
class CustomerRow:
    """One line of the customer list."""

    id: int
    name: str
    phone: str | None
    email: str | None


@dataclass(frozen=True)
class CustomerInfo:
    """Everything stored about one customer (no derived figures, see CustomerFigures)."""

    id: int
    name: str
    phone: str | None
    email: str | None
    address: str
    notes: str
    created_at: datetime
    updated_at: datetime
