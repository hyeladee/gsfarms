"""
Reading customer data (architecture doc §1.3.2).

Read-only: no transaction, no audit entry, no permission check. This is the
door other apps use to look at customers, so they never import crm.models.
Customer list and search selectors come later.
"""

from collections.abc import Iterable

from audit.selectors import audit_actions
from common.errors import NotFound
from common.integrity import IntegrityProblem, audit_gaps
from crm.models import Customer
from crm.shapes import CustomerFigures
from sales import selectors as sales_selectors
from sales.shapes import CustomerSalesTotals


def customer_exists(customer_id: int) -> bool:
    return Customer.objects.filter(pk=customer_id).exists()


def _figures(customer_id: int, totals: CustomerSalesTotals) -> CustomerFigures:
    """The formulas of §4.2, applied to the four sums that `sales` gives."""
    sales_balance = totals.total_purchases - totals.total_paid
    opening_balance = totals.opening_owed - totals.opening_paid
    return CustomerFigures(
        customer_id=customer_id,
        total_purchases=totals.total_purchases,
        total_paid=totals.total_paid,
        sales_balance=sales_balance,
        opening_owed=totals.opening_owed,
        opening_paid=totals.opening_paid,
        opening_balance=opening_balance,
        outstanding_balance=sales_balance + opening_balance,
    )


def customer_figures(customer_id: int) -> CustomerFigures:
    """
    The derived figures of a customer (§4.2). The sums come from `sales`, which
    is the only app that holds sales and opening balances; this function only
    applies the formulas to them. Raises NotFound if there is no such customer.
    """
    if not customer_exists(customer_id):
        raise NotFound("Customer", customer_id)
    return _figures(customer_id, sales_selectors.customer_sales_totals(customer_id))


def customer_figures_many(customer_ids: Iterable[int]) -> dict[int, CustomerFigures]:
    """
    The derived figures of every customer asked for, in at most ten queries
    however many customers there are (§1.3.2). An id that is not a customer is
    left out. The single-record function stays the definition, and a test
    checks that this one agrees with it.
    """
    ids = set(Customer.objects.filter(pk__in=set(customer_ids)).values_list("pk", flat=True))
    totals = sales_selectors.customer_sales_totals_many(ids)
    return {pk: _figures(pk, totals[pk]) for pk in ids}


def integrity_problems() -> list[IntegrityProblem]:
    """Every customer has a CREATE audit entry (§2.4.4 and §2.4.8)."""
    return audit_gaps(
        "CUSTOMER",
        list(Customer.objects.values_list("pk", flat=True)),
        [],
        audit_actions("CUSTOMER"),
    )
