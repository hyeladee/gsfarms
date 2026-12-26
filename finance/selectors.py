"""
Reading finance data (architecture doc §7.1, §7.2).

Read-only: no transaction, no audit entry, no permission check.
"""

from collections import defaultdict
from collections.abc import Iterable
from datetime import date
from decimal import Decimal

from django.db.models import DecimalField, Q, Sum
from django.db.models.functions import Coalesce

from common.errors import NotFound
from common.integrity import IntegrityProblem
from finance.models import FinancialAccount, FinancialTransaction, Payment, PeriodLock
from finance.shapes import PaymentDate, SalePaymentTotals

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


# --- Bulk versions (§1.3.2) ---------------------------------------------------
# Each answers for a whole page of records in a fixed number of queries. The
# single-record functions above stay the definition, and a test checks that
# these give exactly the same answers.


def account_current_balance_many(account_ids: Iterable[int]) -> dict[int, Decimal]:
    """
    The balance of every account asked for, in two queries. An id that is not
    an account is left out (the single version raises NotFound).
    """
    opening = dict(
        FinancialAccount.objects.filter(pk__in=set(account_ids)).values_list(
            "pk", "opening_balance"
        )
    )
    rows = (
        FinancialTransaction.objects.filter(account_id__in=opening)
        .values("account_id")
        .order_by()
        .annotate(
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
    )
    moved = {row["account_id"]: row["money_in"] - row["money_out"] for row in rows}
    return {pk: start + moved.get(pk, _ZERO) for pk, start in opening.items()}


def sale_payment_totals_many(sale_ids: Iterable[int]) -> dict[int, SalePaymentTotals]:
    """
    Money received and paid back for every sale asked for, in one query. Every
    id gets an answer, zeros when the sale has no payments: this app does not
    know which sales exist.
    """
    ids = set(sale_ids)
    rows = (
        Payment.objects.filter(sale_id__in=ids, status=Payment.Status.POSTED)
        .values("sale_id")
        .order_by()
        .annotate(
            paid=Coalesce(
                Sum("amount", filter=Q(type=Payment.Type.PAYMENT)),
                _ZERO,
                output_field=_MONEY,
            ),
            refunded=Coalesce(
                Sum("amount", filter=Q(type=Payment.Type.REFUND)),
                _ZERO,
                output_field=_MONEY,
            ),
        )
    )
    found = {
        row["sale_id"]: SalePaymentTotals(paid=row["paid"], refunded=row["refunded"])
        for row in rows
    }
    return {pk: found.get(pk, SalePaymentTotals(_ZERO, _ZERO)) for pk in ids}


def opening_balance_amount_paid_many(
    opening_balance_ids: Iterable[int],
) -> dict[int, Decimal]:
    """
    Money received toward every opening balance asked for, in one query. Every
    id gets an answer, zero when nothing was paid.
    """
    ids = set(opening_balance_ids)
    rows = (
        Payment.objects.filter(
            opening_balance_id__in=ids,
            type=Payment.Type.PAYMENT,
            status=Payment.Status.POSTED,
        )
        .values("opening_balance_id")
        .order_by()
        .annotate(total=Coalesce(Sum("amount"), _ZERO, output_field=_MONEY))
    )
    found = {row["opening_balance_id"]: row["total"] for row in rows}
    return {pk: found.get(pk, _ZERO) for pk in ids}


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


def payment_dates() -> list[PaymentDate]:
    """Every payment and refund with its target and date, for the integrity check."""
    rows = Payment.objects.values_list(
        "pk", "sale_id", "opening_balance_id", "financial_transaction__date"
    )
    return [PaymentDate(*row) for row in rows]


def integrity_problems() -> list[IntegrityProblem]:
    """
    Every fact of §2.4.4 about the finance tables that the data breaks (§2.4.8).
    Read-only. The checks live in finance/integrity.py, which uses this module,
    so it is imported only when asked for.
    """
    from finance.integrity import find_problems

    return find_problems()
