"""
Reading finance data (architecture doc §7.1, §7.2).

Read-only: no transaction, no audit entry, no permission check.
"""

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


def _posted_total(sale_id: int, payment_type: str) -> Decimal:
    return Payment.objects.filter(
        sale_id=sale_id, type=payment_type, status=Payment.Status.POSTED
    ).aggregate(total=Coalesce(Sum("amount"), _ZERO, output_field=_MONEY))["total"]
