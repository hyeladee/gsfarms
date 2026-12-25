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


@dataclass(frozen=True)
class SaleFigures:
    """All the derived figures of one sale (§6.2), for a list screen."""

    sale_id: int
    subtotal: Decimal
    total: Decimal
    amount_paid: Decimal
    amount_refunded: Decimal
    net_paid: Decimal
    amount_adjusted: Decimal
    effective_total: Decimal
    outstanding_balance: Decimal
    payment_status: str  # UNPAID, PARTIAL, PAID, CLEARED or NOT_APPLICABLE
    refund_status: str  # NONE, PARTIAL or FULL
    return_status: str  # NONE, PARTIAL or FULL


@dataclass(frozen=True)
class OpeningBalanceFigures:
    """The derived figures of one opening balance (§6.2)."""

    opening_balance_id: int
    amount: Decimal
    amount_paid: Decimal
    outstanding_balance: Decimal
    payment_status: str  # UNPAID, PARTIAL, PAID or NOT_APPLICABLE


@dataclass(frozen=True)
class CustomerSalesTotals:
    """
    What `crm` needs to work out a customer's figures (§4.2): the sums over the
    customer's CONFIRMED sales and POSTED opening balances.
    """

    total_purchases: Decimal  # SUM(effective_total)
    total_paid: Decimal  # SUM(net_paid)
    opening_owed: Decimal  # SUM(amount of POSTED opening balances)
    opening_paid: Decimal  # SUM(amount_paid of those)
