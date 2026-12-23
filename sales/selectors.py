"""
Reading sales data (architecture doc §1.3.2 and §6.2).

Read-only: no transaction, no audit entry, no permission check. Each derived
figure is defined here, once (§2.1, principle 3).
"""

from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, Sum
from django.db.models.functions import Coalesce

from finance.selectors import (
    opening_balance_amount_paid,
    sale_amount_paid,
    sale_amount_refunded,
)
from sales.models import (
    CustomerOpeningBalance,
    Sale,
    SaleAdjustment,
    SaleItem,
    SaleReturn,
    SaleReturnItem,
)
from sales.shapes import OpeningBalanceInfo, SaleInfo

_MONEY = DecimalField(max_digits=20, decimal_places=2)


def subtotal(sale_id: int) -> Decimal:
    """The sum of quantity x unit_price over the sale's items (§6.2)."""
    line = ExpressionWrapper(F("quantity") * F("unit_price"), output_field=_MONEY)
    return SaleItem.objects.filter(sale_id=sale_id).aggregate(
        total=Coalesce(Sum(line), Decimal("0.00"), output_field=_MONEY)
    )["total"]


def quantity_on_sale(sale_id: int, batch_id: int) -> int:
    """Birds of one batch that the sale's items ask for, added together."""
    return SaleItem.objects.filter(sale_id=sale_id, batch_id=batch_id).aggregate(
        total=Coalesce(Sum("quantity"), 0)
    )["total"]


def total(sale_id: int) -> Decimal:
    """The agreed amount of the sale: subtotal minus discount (§6.2)."""
    discount = (
        Sale.objects.filter(pk=sale_id).values_list("discount", flat=True).first()
    )
    return subtotal(sale_id) - (discount or Decimal("0.00"))


def batch_ids(sale_id: int) -> list[int]:
    """The batches the sale's items use, each once, in ascending id (§2.1)."""
    return sorted(
        SaleItem.objects.filter(sale_id=sale_id)
        .values_list("batch_id", flat=True)
        .distinct()
    )


def returned_quantity(sale_item_id: int) -> int:
    """Birds of one sale item that came back, POSTED returns only (§6.2)."""
    return SaleReturnItem.objects.filter(
        sale_item_id=sale_item_id, sale_return__status=SaleReturn.Status.POSTED
    ).aggregate(total=Coalesce(Sum("quantity"), 0))["total"]


def returnable_quantity(sale_item_id: int) -> int:
    """Sold minus returned (§6.2). 0 if the sale is not CONFIRMED."""
    sold = (
        SaleItem.objects.filter(pk=sale_item_id, sale__status=Sale.Status.CONFIRMED)
        .values_list("quantity", flat=True)
        .first()
    )
    if sold is None:
        return 0
    return sold - returned_quantity(sale_item_id)


def return_status(sale_id: int) -> str:
    """NONE, PARTIAL or FULL (§6.2)."""
    returned = SaleReturnItem.objects.filter(
        sale_return__sale_id=sale_id, sale_return__status=SaleReturn.Status.POSTED
    ).aggregate(total=Coalesce(Sum("quantity"), 0))["total"]
    if not returned:
        return "NONE"
    sold = SaleItem.objects.filter(sale_id=sale_id).aggregate(
        total=Coalesce(Sum("quantity"), 0)
    )["total"]
    # No line can return more than it sold, so equal totals mean every line.
    return "FULL" if returned == sold else "PARTIAL"


def batch_has_confirmed_sale(batch_id: int) -> bool:
    """Whether any confirmed sale has an item from the batch (§2.4.3)."""
    return SaleItem.objects.filter(
        batch_id=batch_id, sale__status=Sale.Status.CONFIRMED
    ).exists()


def get_sale(sale_id: int) -> SaleInfo | None:
    """The sale's facts for other apps, or None if there is no such sale."""
    sale = Sale.objects.filter(pk=sale_id).first()
    if sale is None:
        return None
    return _info(sale)


def _info(sale: Sale) -> SaleInfo:
    return SaleInfo(
        id=sale.pk,
        customer_id=sale.customer_id,
        status=sale.status,
        date=sale.date,
    )


def amount_paid(sale_id: int) -> Decimal:
    """Money received on the sale, POSTED payments only (§6.2)."""
    return sale_amount_paid(sale_id)


def amount_refunded(sale_id: int) -> Decimal:
    """Money paid back on the sale, POSTED refunds only (§6.2)."""
    return sale_amount_refunded(sale_id)


def amount_adjusted(sale_id: int) -> Decimal:
    """What POSTED adjustments have taken off the sale (§6.2)."""
    return SaleAdjustment.objects.filter(
        sale_id=sale_id, status=SaleAdjustment.Status.POSTED
    ).aggregate(
        total=Coalesce(Sum("amount"), Decimal("0.00"), output_field=_MONEY)
    )["total"]


def outstanding_balance(sale_id: int) -> Decimal:
    """
    What the customer still owes on the sale (§6.2): total - amount_paid -
    amount_adjusted. A refund appears in both effective_total and net_paid, so
    it cancels out and never creates a new debt. A sale that is not CONFIRMED
    owes nothing.
    """
    status = Sale.objects.filter(pk=sale_id).values_list("status", flat=True).first()
    if status != Sale.Status.CONFIRMED:
        return Decimal("0.00")
    return total(sale_id) - amount_paid(sale_id) - amount_adjusted(sale_id)


def payment_status(sale_id: int) -> str:
    """UNPAID, PARTIAL, PAID, CLEARED, or NOT_APPLICABLE (§6.2)."""
    status = Sale.objects.filter(pk=sale_id).values_list("status", flat=True).first()
    if status != Sale.Status.CONFIRMED:
        return "NOT_APPLICABLE"
    owed = outstanding_balance(sale_id)
    paid = amount_paid(sale_id)
    if owed > 0:
        return "PARTIAL" if paid > 0 else "UNPAID"
    return "PAID" if paid > 0 else "CLEARED"


def get_opening_balance(opening_balance_id: int) -> OpeningBalanceInfo | None:
    """An opening balance's facts for other apps, or None if there is none."""
    found = CustomerOpeningBalance.objects.filter(pk=opening_balance_id).first()
    if found is None:
        return None
    return OpeningBalanceInfo(
        id=found.pk,
        customer_id=found.customer_id,
        status=found.status,
        date=found.date,
    )


def opening_balance_paid(opening_balance_id: int) -> Decimal:
    """Money received toward the opening balance, POSTED payments only (§6.2)."""
    return opening_balance_amount_paid(opening_balance_id)


def opening_balance_outstanding(opening_balance_id: int) -> Decimal:
    """
    What the customer still owes on the opening balance (§6.2): amount minus
    what has been paid while it is POSTED, and 0 once it is VOIDED. Never
    revenue, and never part of any sale's figures.
    """
    row = (
        CustomerOpeningBalance.objects.filter(pk=opening_balance_id)
        .values_list("status", "amount")
        .first()
    )
    if row is None or row[0] != CustomerOpeningBalance.Status.POSTED:
        return Decimal("0.00")
    return row[1] - opening_balance_paid(opening_balance_id)


def opening_balance_payment_status(opening_balance_id: int) -> str:
    """UNPAID, PARTIAL, PAID, or NOT_APPLICABLE once voided (§6.2)."""
    status = (
        CustomerOpeningBalance.objects.filter(pk=opening_balance_id)
        .values_list("status", flat=True)
        .first()
    )
    if status != CustomerOpeningBalance.Status.POSTED:
        return "NOT_APPLICABLE"
    if opening_balance_outstanding(opening_balance_id) == 0:
        return "PAID"
    return "PARTIAL" if opening_balance_paid(opening_balance_id) > 0 else "UNPAID"
