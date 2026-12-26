"""
The integrity check for the sales tables (architecture doc §2.4.4 and §2.4.8).

Read-only. Called through `sales.selectors.integrity_problems()`. It reaches
the farm movements and the finance payments only through their selectors.
"""

from collections import defaultdict

from django.db.models import Count

from audit.selectors import audit_actions
from common.dates import today
from common.integrity import IntegrityProblem, audit_gaps, collect, problem_for
from farm.selectors import movement_counts
from finance.selectors import payment_dates
from sales import selectors
from sales.models import (
    CustomerOpeningBalance,
    Sale,
    SaleAdjustment,
    SaleItem,
    SaleReturn,
    SaleReturnItem,
)


def find_problems() -> list[IntegrityProblem]:
    sale_ids = list(Sale.objects.values_list("pk", flat=True))
    figures = selectors.sale_figures(sale_ids)
    return [
        *_sales_and_stock(),
        *_sale_figures(figures),
        *_returns(),
        *_opening_balances(),
        *_dates(),
        *_audit(),
    ]


def _sales_and_stock() -> list[IntegrityProblem]:
    """What movements each kind of sale has, item by item."""
    sold = movement_counts("SALE")
    reversed_ = movement_counts("SALE_REVERSAL")
    sales = {
        pk: (status, confirmed_at is not None)
        for pk, status, confirmed_at in Sale.objects.values_list(
            "pk", "status", "confirmed_at"
        )
    }
    draft_with_movements, confirmed_wrong, cancelled_wrong = [], [], []
    for item_id, sale_id in SaleItem.objects.values_list("pk", "sale_id"):
        status, was_confirmed = sales[sale_id]
        pair = (sold.get(item_id, 0), reversed_.get(item_id, 0))
        if status == Sale.Status.DRAFT:
            if pair != (0, 0):
                draft_with_movements.append(sale_id)
        elif status == Sale.Status.CONFIRMED:
            if pair != (1, 0):
                confirmed_wrong.append(sale_id)
        elif pair != ((1, 1) if was_confirmed else (0, 0)):
            cancelled_wrong.append(sale_id)
    return collect(
        problem_for(
            "sales_stock.draft_has_movements",
            "draft sales with bird movements",
            draft_with_movements,
        ),
        problem_for(
            "sales_stock.confirmed_movements",
            "confirmed sales without exactly one SALE movement per item",
            confirmed_wrong,
        ),
        problem_for(
            "sales_stock.cancelled_movements",
            "cancelled sales without the SALE and SALE_REVERSAL movements they should have",
            cancelled_wrong,
        ),
    )


def _sale_figures(figures) -> list[IntegrityProblem]:
    """Totals, discounts, cancelled sales and the money figures of every sale."""
    rows = {
        pk: (status, discount, date, confirmed_at)
        for pk, status, discount, date, confirmed_at in Sale.objects.values_list(
            "pk", "status", "discount", "date", "confirmed_at"
        )
    }
    posted_returns = set(
        SaleReturn.objects.filter(status=SaleReturn.Status.POSTED).values_list(
            "sale_id", flat=True
        )
    )
    posted_adjustments = set(
        SaleAdjustment.objects.filter(status=SaleAdjustment.Status.POSTED).values_list(
            "sale_id", flat=True
        )
    )
    negative_discount, no_date, bad_discount, not_positive = [], [], [], []
    cancelled_paid, cancelled_other = [], []
    over_refunded, negative_balance, draft_with_money = [], [], []
    for pk, (status, discount, date, confirmed_at) in rows.items():
        figure = figures[pk]
        if discount < 0:
            negative_discount.append(pk)
        if status == Sale.Status.CONFIRMED:
            if date is None or confirmed_at is None:
                no_date.append(pk)
            if discount > figure.subtotal:
                bad_discount.append(pk)
            elif figure.total <= 0:
                not_positive.append(pk)
        if status == Sale.Status.CANCELLED:
            if figure.net_paid != 0:
                cancelled_paid.append(pk)
            if pk in posted_returns or pk in posted_adjustments:
                cancelled_other.append(pk)
        if figure.amount_refunded > figure.amount_paid:
            over_refunded.append(pk)
        if figure.outstanding_balance < 0:
            negative_balance.append(pk)
        if status == Sale.Status.DRAFT and (figure.amount_paid != 0 or figure.amount_refunded != 0):
            draft_with_money.append(pk)
    return collect(
        problem_for("sales.discount_negative", "sales with a negative discount", negative_discount),
        problem_for(
            "sales.confirmed_without_date",
            "confirmed sales without a date or a confirmation time",
            no_date,
        ),
        problem_for(
            "sales.discount_exceeds_subtotal",
            "confirmed sales whose discount is more than the subtotal",
            bad_discount,
        ),
        problem_for(
            "sales.total_not_positive", "confirmed sales whose total is not above zero", not_positive
        ),
        problem_for(
            "sales.cancelled_has_money",
            "cancelled sales with money still paid in (net_paid is not 0)",
            cancelled_paid,
        ),
        problem_for(
            "sales.cancelled_has_returns_or_adjustments",
            "cancelled sales with a POSTED return or adjustment",
            cancelled_other,
        ),
        problem_for(
            "money.refund_exceeds_paid",
            "sales refunded for more than was paid",
            over_refunded,
        ),
        problem_for(
            "money.balance_negative", "sales with a negative outstanding balance", negative_balance
        ),
        problem_for(
            "money.draft_has_money",
            "draft sales with a payment or refund on them",
            draft_with_money,
        ),
    )


def _returns() -> list[IntegrityProblem]:
    """No sale item has more birds back than it sold."""
    items = dict(SaleItem.objects.values_list("pk", "quantity"))
    returned = selectors.returned_quantity_many(items)
    return collect(
        problem_for(
            "returns.more_than_sold",
            "sale items with more birds returned than sold",
            [pk for pk, sold in items.items() if returned[pk] > sold],
        )
    )


def _opening_balances() -> list[IntegrityProblem]:
    ids = list(CustomerOpeningBalance.objects.values_list("pk", flat=True))
    figures = selectors.opening_balance_figures(ids)
    voided = set(
        CustomerOpeningBalance.objects.filter(
            status=CustomerOpeningBalance.Status.VOIDED
        ).values_list("pk", flat=True)
    )
    several = (
        CustomerOpeningBalance.objects.filter(status=CustomerOpeningBalance.Status.POSTED)
        .values("customer_id")
        .order_by()
        .annotate(n=Count("pk"))
        .filter(n__gt=1)
        .values_list("customer_id", flat=True)
    )
    return collect(
        problem_for(
            "money.opening_overpaid",
            "opening balances paid for more than their amount",
            [pk for pk, f in figures.items() if f.amount_paid > f.amount],
        ),
        problem_for(
            "money.opening_voided_with_payment",
            "voided opening balances that still have a POSTED payment",
            [pk for pk in voided if figures[pk].amount_paid > 0],
        ),
        problem_for(
            "money.opening_several_posted",
            "customers with more than one POSTED opening balance",
            several,
        ),
    )


def _dates() -> list[IntegrityProblem]:
    """Nothing after today, and no payment before its sale or opening balance."""
    day = today()
    sale_dates = dict(Sale.objects.values_list("pk", "date"))
    balance_dates = dict(CustomerOpeningBalance.objects.values_list("pk", "date"))
    before = []
    for payment in payment_dates():
        target = (
            sale_dates.get(payment.sale_id)
            if payment.sale_id is not None
            else balance_dates.get(payment.opening_balance_id)
        )
        if target is None or payment.date < target:
            before.append(payment.payment_id)
    return collect(
        problem_for(
            "dates.payment_before_target",
            "payments dated before their sale or opening balance (or on a sale with no date)",
            before,
        ),
        problem_for(
            "dates.future",
            "sales dated after today",
            Sale.objects.filter(date__gt=day).values_list("pk", flat=True),
        ),
        problem_for(
            "dates.future",
            "returns dated after today",
            SaleReturn.objects.filter(date__gt=day).values_list("pk", flat=True),
        ),
        problem_for(
            "dates.future",
            "adjustments dated after today",
            SaleAdjustment.objects.filter(date__gt=day).values_list("pk", flat=True),
        ),
        problem_for(
            "dates.future",
            "opening balances dated after today",
            CustomerOpeningBalance.objects.filter(date__gt=day).values_list(
                "pk", flat=True
            ),
        ),
    )


def _audit() -> list[IntegrityProblem]:
    problems = []
    for entity, model in (("SALE", Sale), ("SALE_ITEM", SaleItem)):
        problems += audit_gaps(
            entity,
            list(model.objects.values_list("pk", flat=True)),
            [],
            audit_actions(entity),
        )
    for entity, model in (
        ("SALE_RETURN", SaleReturn),
        ("SALE_ADJUSTMENT", SaleAdjustment),
        ("OPENING_BALANCE", CustomerOpeningBalance),
    ):
        problems += audit_gaps(
            entity,
            list(model.objects.values_list("pk", flat=True)),
            list(
                model.objects.filter(status=model.Status.VOIDED).values_list(
                    "pk", flat=True
                )
            ),
            audit_actions(entity),
        )
    return problems
