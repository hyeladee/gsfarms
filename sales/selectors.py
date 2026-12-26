"""
Reading sales data (architecture doc §1.3.2 and §6.2).

Read-only: no transaction, no audit entry, no permission check. Each derived
figure is defined here, once (§2.1, principle 3).
"""

from collections.abc import Iterable
from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, Sum
from django.db.models.functions import Coalesce

from common.integrity import IntegrityProblem
from finance.selectors import (
    opening_balance_amount_paid,
    opening_balance_amount_paid_many,
    sale_amount_paid,
    sale_amount_refunded,
    sale_payment_totals_many,
)
from sales.models import (
    CustomerOpeningBalance,
    Sale,
    SaleAdjustment,
    SaleItem,
    SaleReturn,
    SaleReturnItem,
)
from sales.shapes import (
    CustomerSalesTotals,
    OpeningBalanceFigures,
    OpeningBalanceInfo,
    SaleFigures,
    SaleInfo,
)

_MONEY = DecimalField(max_digits=20, decimal_places=2)
_ZERO = Decimal("0.00")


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


def net_paid(sale_id: int) -> Decimal:
    """Money received minus money paid back (§6.2)."""
    return amount_paid(sale_id) - amount_refunded(sale_id)


def effective_total(sale_id: int) -> Decimal:
    """What the sale is worth after refunds and adjustments (§6.2)."""
    return total(sale_id) - amount_refunded(sale_id) - amount_adjusted(sale_id)


def refund_status(sale_id: int) -> str:
    """NONE, PARTIAL or FULL (§6.2): how much of what was paid has been paid back."""
    refunded = amount_refunded(sale_id)
    if refunded == 0:
        return "NONE"
    return "FULL" if refunded == amount_paid(sale_id) else "PARTIAL"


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


def customer_sales_totals(customer_id: int) -> CustomerSalesTotals:
    """
    The sums `crm` needs for a customer (§4.2), taken one sale and one opening
    balance at a time from the single-record functions above, so this is the
    definition. Only CONFIRMED sales and POSTED opening balances count.
    """
    sale_ids = Sale.objects.filter(
        customer_id=customer_id, status=Sale.Status.CONFIRMED
    ).values_list("pk", flat=True)
    balances = CustomerOpeningBalance.objects.filter(
        customer_id=customer_id, status=CustomerOpeningBalance.Status.POSTED
    )
    return CustomerSalesTotals(
        total_purchases=sum((effective_total(pk) for pk in sale_ids), _ZERO),
        total_paid=sum((net_paid(pk) for pk in sale_ids), _ZERO),
        opening_owed=sum((b.amount for b in balances), _ZERO),
        opening_paid=sum((opening_balance_paid(b.pk) for b in balances), _ZERO),
    )


# --- Bulk versions (§1.3.2) ---------------------------------------------------
# Each answers for a whole page of records in a fixed number of queries. The
# single-record functions above stay the definition, and a test checks that
# these give exactly the same answers.


def _by(queryset, key: str, **sums) -> dict:
    """{key value: row of the named sums} in one grouped query."""
    rows = queryset.values(key).order_by().annotate(**sums)
    return {row[key]: row for row in rows}


def sale_figures(sale_ids: Iterable[int]) -> dict[int, SaleFigures]:
    """
    Every derived figure of every sale asked for, in five queries (the sales,
    their items, their payments, their adjustments and their returns). An id
    that is not a sale is left out.
    """
    sales = {
        pk: (status, discount)
        for pk, status, discount in Sale.objects.filter(
            pk__in=set(sale_ids)
        ).values_list("pk", "status", "discount")
    }
    line = ExpressionWrapper(F("quantity") * F("unit_price"), output_field=_MONEY)
    items = _by(
        SaleItem.objects.filter(sale_id__in=sales),
        "sale_id",
        lines=Coalesce(Sum(line), _ZERO, output_field=_MONEY),
        birds=Coalesce(Sum("quantity"), 0),
    )
    payments = sale_payment_totals_many(sales)
    adjusted = _by(
        SaleAdjustment.objects.filter(
            sale_id__in=sales, status=SaleAdjustment.Status.POSTED
        ),
        "sale_id",
        amount=Coalesce(Sum("amount"), _ZERO, output_field=_MONEY),
    )
    returned = _by(
        SaleReturnItem.objects.filter(
            sale_return__sale_id__in=sales,
            sale_return__status=SaleReturn.Status.POSTED,
        ),
        "sale_return__sale_id",
        birds=Coalesce(Sum("quantity"), 0),
    )
    figures = {}
    for sale_id, (status, discount) in sales.items():
        lines = items[sale_id]["lines"] if sale_id in items else _ZERO
        sold = items[sale_id]["birds"] if sale_id in items else 0
        paid = payments[sale_id].paid
        refunded = payments[sale_id].refunded
        taken_off = adjusted[sale_id]["amount"] if sale_id in adjusted else _ZERO
        back = returned[sale_id]["birds"] if sale_id in returned else 0
        agreed = lines - (discount or _ZERO)
        owed = _ZERO
        payment = "NOT_APPLICABLE"
        if status == Sale.Status.CONFIRMED:
            owed = agreed - paid - taken_off
            if owed > 0:
                payment = "PARTIAL" if paid > 0 else "UNPAID"
            else:
                payment = "PAID" if paid > 0 else "CLEARED"
        if refunded == 0:
            refund = "NONE"
        else:
            refund = "FULL" if refunded == paid else "PARTIAL"
        if not back:
            returns = "NONE"
        else:
            returns = "FULL" if back == sold else "PARTIAL"
        figures[sale_id] = SaleFigures(
            sale_id=sale_id,
            subtotal=lines,
            total=agreed,
            amount_paid=paid,
            amount_refunded=refunded,
            net_paid=paid - refunded,
            amount_adjusted=taken_off,
            effective_total=agreed - refunded - taken_off,
            outstanding_balance=owed,
            payment_status=payment,
            refund_status=refund,
            return_status=returns,
        )
    return figures


def opening_balance_figures(
    opening_balance_ids: Iterable[int],
) -> dict[int, OpeningBalanceFigures]:
    """
    The derived figures of every opening balance asked for, in two queries. An
    id that is not an opening balance is left out.
    """
    balances = {
        pk: (status, amount)
        for pk, status, amount in CustomerOpeningBalance.objects.filter(
            pk__in=set(opening_balance_ids)
        ).values_list("pk", "status", "amount")
    }
    paid = opening_balance_amount_paid_many(balances)
    figures = {}
    for pk, (status, amount) in balances.items():
        if status != CustomerOpeningBalance.Status.POSTED:
            owed, payment = _ZERO, "NOT_APPLICABLE"
        else:
            owed = amount - paid[pk]
            if owed == 0:
                payment = "PAID"
            else:
                payment = "PARTIAL" if paid[pk] > 0 else "UNPAID"
        figures[pk] = OpeningBalanceFigures(
            opening_balance_id=pk,
            amount=amount,
            amount_paid=paid[pk],
            outstanding_balance=owed,
            payment_status=payment,
        )
    return figures


def returned_quantity_many(sale_item_ids: Iterable[int]) -> dict[int, int]:
    """
    Birds that came back for every sale item asked for, in one query. Every id
    is answered, 0 when nothing came back, as the single version does.
    """
    ids = set(sale_item_ids)
    found = _by(
        SaleReturnItem.objects.filter(
            sale_item_id__in=ids, sale_return__status=SaleReturn.Status.POSTED
        ),
        "sale_item_id",
        birds=Coalesce(Sum("quantity"), 0),
    )
    return {pk: found[pk]["birds"] if pk in found else 0 for pk in ids}


def returnable_quantity_many(sale_item_ids: Iterable[int]) -> dict[int, int]:
    """
    Sold minus returned for every sale item asked for, in two queries. Every
    id is answered: 0 for an item of a sale that is not CONFIRMED, and for an
    id that is not an item, as the single version does.
    """
    ids = set(sale_item_ids)
    sold = dict(
        SaleItem.objects.filter(
            pk__in=ids, sale__status=Sale.Status.CONFIRMED
        ).values_list("pk", "quantity")
    )
    back = returned_quantity_many(sold)
    return {pk: sold[pk] - back[pk] if pk in sold else 0 for pk in ids}


def customer_sales_totals_many(
    customer_ids: Iterable[int],
) -> dict[int, CustomerSalesTotals]:
    """
    The sums `crm` needs, for every customer asked for, in at most nine queries
    however many customers there are (a part with no rows to look at asks
    nothing). Every id is answered, zeros when the customer has
    no sales (this app does not know which customers exist). It adds up
    sale_figures() and opening_balance_figures(), so a customer's totals can
    never disagree with the figures of that customer's sales.
    """
    ids = set(customer_ids)
    sale_owner = dict(
        Sale.objects.filter(
            customer_id__in=ids, status=Sale.Status.CONFIRMED
        ).values_list("pk", "customer_id")
    )
    balance_owner = dict(
        CustomerOpeningBalance.objects.filter(
            customer_id__in=ids, status=CustomerOpeningBalance.Status.POSTED
        ).values_list("pk", "customer_id")
    )
    sums = {pk: [_ZERO, _ZERO, _ZERO, _ZERO] for pk in ids}
    for sale_id, figures in sale_figures(sale_owner).items():
        row = sums[sale_owner[sale_id]]
        row[0] += figures.effective_total
        row[1] += figures.net_paid
    for pk, figures in opening_balance_figures(balance_owner).items():
        row = sums[balance_owner[pk]]
        row[2] += figures.amount
        row[3] += figures.amount_paid
    return {pk: CustomerSalesTotals(*row) for pk, row in sums.items()}


def integrity_problems() -> list[IntegrityProblem]:
    """
    Every fact of §2.4.4 about the sales tables that the data breaks (§2.4.8).
    Read-only. The checks live in sales/integrity.py, which uses this module,
    so it is imported only when asked for.
    """
    from sales.integrity import find_problems

    return find_problems()
