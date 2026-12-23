"""
Reading finance data (architecture doc §7.1, §7.2).

Read-only: no transaction, no audit entry, no permission check.
"""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db.models import DecimalField, Q, Sum
from django.db.models.functions import Coalesce

from common.errors import NotFound
from finance.models import FinancialAccount, FinancialTransaction, Payment, PeriodLock

_MONEY = DecimalField(max_digits=20, decimal_places=2)
_ZERO = Decimal("0.00")


def lock_date() -> date | None:
    """The current lock date: the newest row's date, or None if never set."""
    return (
        PeriodLock.objects.order_by("-id")
        .values_list("locked_until", flat=True)
        .first()
    )


def account_has_transactions(account_id: int) -> bool:
    """
    True once any FinancialTransaction exists on the account, a voided one or
    a reversal included (§7.3: opening figures can change only before that).
    """
    return FinancialTransaction.objects.filter(account_id=account_id).exists()


def account_current_balance(account_id: int) -> Decimal:
    """
    opening_balance + money in - money out, over every transaction of the
    account, voided ones and their reversals included, which cancel each other
    out (§7.2). The one definition of an account balance.
    """
    opening = (
        FinancialAccount.objects.filter(pk=account_id)
        .values_list("opening_balance", flat=True)
        .first()
    )
    if opening is None:
        raise NotFound("FinancialAccount", account_id)
    totals = FinancialTransaction.objects.filter(account_id=account_id).aggregate(
        money_in=Coalesce(
            Sum("amount", filter=Q(direction=FinancialTransaction.Direction.IN)),
            _ZERO,
            output_field=_MONEY,
        ),
        money_out=Coalesce(
            Sum("amount", filter=Q(direction=FinancialTransaction.Direction.OUT)),
            _ZERO,
            output_field=_MONEY,
        ),
    )
    return opening + totals["money_in"] - totals["money_out"]


def sale_amount_paid(sale_id: int) -> Decimal:
    """Money received on the sale: its POSTED payments of type PAYMENT (§6.2)."""
    return _posted_total(sale_id, Payment.Type.PAYMENT)


def sale_amount_refunded(sale_id: int) -> Decimal:
    """Money paid back on the sale: its POSTED payments of type REFUND (§6.2)."""
    return _posted_total(sale_id, Payment.Type.REFUND)


def opening_balance_amount_paid(opening_balance_id: int) -> Decimal:
    """Money received toward an opening balance: its POSTED payments (§6.2)."""
    return Payment.objects.filter(
        opening_balance_id=opening_balance_id,
        type=Payment.Type.PAYMENT,
        status=Payment.Status.POSTED,
    ).aggregate(total=Coalesce(Sum("amount"), _ZERO, output_field=_MONEY))["total"]


def _posted_total(sale_id: int, payment_type: str) -> Decimal:
    return Payment.objects.filter(
        sale_id=sale_id, type=payment_type, status=Payment.Status.POSTED
    ).aggregate(total=Coalesce(Sum("amount"), _ZERO, output_field=_MONEY))["total"]


def account_lowest_balance_since(account_id: int, since: date) -> Decimal:
    """
    The lowest the account balance reaches at the end of any day from `since`
    to today (§2.4.7). Voided transactions and their reversals are left out, so
    a mistake that was voided does not block the corrected entry.

    Callers hold the account lock (acquire_account_lock) so the answer cannot
    change before they write.
    """
    opening = (
        FinancialAccount.objects.filter(pk=account_id)
        .values_list("opening_balance", flat=True)
        .first()
    )
    if opening is None:
        raise NotFound("FinancialAccount", account_id)
    live = FinancialTransaction.objects.filter(
        account_id=account_id, reversal__isnull=True
    ).exclude(type=FinancialTransaction.Type.REVERSAL)
    events = [
        (day, amount if direction == FinancialTransaction.Direction.IN else -amount)
        for day, direction, amount in live.values_list("date", "direction", "amount")
    ]
    return _lowest_running_total(opening, events, since)


def sale_lowest_net_paid_since(sale_id: int, since: date) -> Decimal:
    """
    The lowest net_paid (payments minus refunds) of the sale at the end of any
    day from `since` to today (§7.3, record_refund). Voided rows are left out.
    Each row counts on the date of its transaction.
    """
    rows = Payment.objects.filter(
        sale_id=sale_id, status=Payment.Status.POSTED
    ).values_list("financial_transaction__date", "type", "amount")
    events = [
        (day, amount if kind == Payment.Type.PAYMENT else -amount)
        for day, kind, amount in rows
    ]
    return _lowest_running_total(_ZERO, events, since)


def _lowest_running_total(
    start: Decimal, events: list[tuple[date, Decimal]], since: date
) -> Decimal:
    """
    Add up (date, signed amount) events day by day. The total at the end of
    `since` counts every event on or before it. Then each later day-end is
    checked, and the lowest day-end total is returned.
    """
    total = start + sum((a for d, a in events if d <= since), _ZERO)
    lowest = total
    by_day: dict[date, Decimal] = defaultdict(lambda: _ZERO)
    for day, amount in events:
        if day > since:
            by_day[day] += amount
    for day in sorted(by_day):
        total += by_day[day]
        lowest = min(lowest, total)
    return lowest
