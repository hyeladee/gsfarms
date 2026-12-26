"""
Step 23b: the sales derived figures and their bulk versions (§1.3.2, §6.2).

The single-record functions are the definition. Each bulk function must give
exactly the same answer, in a number of queries that does not grow with the
number of records.
"""

from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from crm import services as crm_services
from crm.shapes import CustomerData
from finance import services as finance_services
from finance.tests.test_figures import FigureWorld
from sales import selectors, services
from sales.models import SaleItem
from sales.shapes import (
    CustomerSalesTotals,
    OpeningBalanceFigures,
    ReturnLine,
    SaleFigures,
)

D = Decimal
ZERO = D("0.00")


class SalesFigureWorld(FigureWorld):
    """
    The finance figure world (sale A: 1,000.00 paid, 150.00 refunded; sale B:
    500.00 with 300.00 paid; Bola's opening balance of 900.00 with 250.00 paid)
    with more sales of every shape.
    """

    def build_world(self):
        super().build_world()
        self.a, self.b = self.sale, self.second_sale
        # A: 4 of 10 birds came back. B: all 5 came back, 50.00 adjusted off,
        # and a 30.00 adjustment that was voided.
        self.item_a = SaleItem.objects.get(sale=self.a)
        self.item_b = SaleItem.objects.get(sale=self.b)
        services.record_return(
            self.a.pk, [ReturnLine(self.item_a.pk, 4)], None, "Sick on arrival", self.manager
        )
        services.record_return(
            self.b.pk, [ReturnLine(self.item_b.pk, 5)], None, "Wrong size", self.manager
        )
        services.record_sale_adjustment(
            self.b.pk, D("50.00"), "DISCOUNT", "Agreed later", self.manager
        )
        undone = services.record_sale_adjustment(
            self.b.pk, D("30.00"), "DISCOUNT", "Typed twice", self.manager
        )
        services.void_sale_adjustment(undone.pk, "typed twice", self.manager)
        # C: Bola's sale with a 10.00 discount, nothing paid.
        draft = services.create_draft_sale(self.lender.pk, self.staff)
        services.add_sale_item(
            draft.pk, self.product.pk, self.batch.pk, 3, D("100.00"), self.staff
        )
        services.update_draft_sale(draft.pk, {"discount": D("10.00")}, self.staff)
        self.c = services.confirm_sale(draft.pk, self.manager, self.sale_date)
        # D: paid 200.00 and all of it paid back.
        self.d = self.confirmed_sale(self.customer, self.product, self.batch, 2, "100.00")
        self.pay("200.00", sale=self.d)
        finance_services.record_refund(
            self.d.pk, D("200.00"), self.bank.pk, "BANK", self.accountant
        )
        # E: confirmed, paid, refunded and cancelled (money history stays).
        self.e = self.confirmed_sale(self.customer, self.product, self.batch, 1, "100.00")
        self.pay("100.00", sale=self.e)
        finance_services.record_refund(
            self.e.pk, D("100.00"), self.bank.pk, "BANK", self.accountant
        )
        services.cancel_sale(self.e.pk, "customer changed mind", self.manager)
        # F: a draft with an item. G: a draft with nothing in it.
        self.f = services.create_draft_sale(self.customer.pk, self.staff)
        services.add_sale_item(
            self.f.pk, self.product.pk, self.batch.pk, 2, D("75.50"), self.staff
        )
        self.g = services.create_draft_sale(self.customer.pk, self.staff)
        # H: 100.00, all adjusted away and nothing paid.
        self.h = self.confirmed_sale(self.customer, self.product, self.batch, 1, "100.00")
        services.record_sale_adjustment(
            self.h.pk, D("100.00"), "DISCOUNT", "Goodwill", self.manager
        )
        # A customer whose only opening balance was voided, and one with nothing.
        self.voided_customer = crm_services.create_customer(
            CustomerData(name="Chidi"), self.admin
        )
        gone = services.record_opening_balance(
            self.voided_customer.pk, D("75.00"), "Excel balance", self.manager
        )
        services.void_opening_balance(gone.pk, "entered twice", self.manager)
        self.voided_balance = gone
        self.nobody = crm_services.create_customer(CustomerData(name="Emeka"), self.admin)

    def sale_ids(self):
        return [s.pk for s in (self.a, self.b, self.c, self.d, self.e, self.f, self.g, self.h)]


class SalesFigureTestCase(SalesFigureWorld, TestCase):
    def setUp(self):
        self.build_world()


class NewSingleFunctionTests(SalesFigureTestCase):
    def test_the_worked_example_of_the_doc(self):
        # Sale A: total 1000, paid 1000, then 150 refunded (the doc's 100,000 /
        # 20,000 example at a smaller scale).
        pk = self.a.pk
        self.assertEqual(selectors.net_paid(pk), D("850.00"))
        self.assertEqual(selectors.effective_total(pk), D("850.00"))
        self.assertEqual(selectors.outstanding_balance(pk), ZERO)
        self.assertEqual(selectors.payment_status(pk), "PAID")
        self.assertEqual(selectors.refund_status(pk), "PARTIAL")

    def test_the_refund_statuses(self):
        self.assertEqual(selectors.refund_status(self.b.pk), "NONE")
        self.assertEqual(selectors.refund_status(self.d.pk), "FULL")
        self.assertEqual(selectors.refund_status(self.g.pk), "NONE")

    def test_a_voided_refund_no_longer_counts(self):
        refund = self.d.payments.filter(type="REFUND").get()
        finance_services.void_payment(refund.pk, "wrong amount", self.accountant)
        self.assertEqual(selectors.refund_status(self.d.pk), "NONE")
        self.assertEqual(selectors.net_paid(self.d.pk), D("200.00"))

    def test_effective_total_less_net_paid_is_the_outstanding_balance(self):
        for pk in self.sale_ids():
            if selectors.payment_status(pk) != "NOT_APPLICABLE":
                self.assertEqual(
                    selectors.effective_total(pk) - selectors.net_paid(pk),
                    selectors.outstanding_balance(pk),
                )


class SaleFigureTests(SalesFigureTestCase):
    def test_fixed_figures(self):
        got = selectors.sale_figures(self.sale_ids())
        self.assertEqual(
            got[self.a.pk],
            SaleFigures(
                self.a.pk, D("1000.00"), D("1000.00"), D("1000.00"), D("150.00"),
                D("850.00"), ZERO, D("850.00"), ZERO, "PAID", "PARTIAL", "PARTIAL",
            ),
        )
        self.assertEqual(
            got[self.b.pk],
            SaleFigures(
                self.b.pk, D("500.00"), D("500.00"), D("300.00"), ZERO,
                D("300.00"), D("50.00"), D("450.00"), D("150.00"), "PARTIAL", "NONE", "FULL",
            ),
        )
        self.assertEqual(
            got[self.c.pk],
            SaleFigures(
                self.c.pk, D("300.00"), D("290.00"), ZERO, ZERO, ZERO, ZERO,
                D("290.00"), D("290.00"), "UNPAID", "NONE", "NONE",
            ),
        )
        self.assertEqual(
            got[self.d.pk],
            SaleFigures(
                self.d.pk, D("200.00"), D("200.00"), D("200.00"), D("200.00"),
                ZERO, ZERO, ZERO, ZERO, "PAID", "FULL", "NONE",
            ),
        )
        # Cancelled: the money history stays, but nothing is owed.
        self.assertEqual(
            got[self.e.pk],
            SaleFigures(
                self.e.pk, D("100.00"), D("100.00"), D("100.00"), D("100.00"),
                ZERO, ZERO, ZERO, ZERO, "NOT_APPLICABLE", "FULL", "NONE",
            ),
        )
        # Drafts owe nothing, whatever is in them.
        self.assertEqual(
            got[self.f.pk],
            SaleFigures(
                self.f.pk, D("151.00"), D("151.00"), ZERO, ZERO, ZERO, ZERO,
                D("151.00"), ZERO, "NOT_APPLICABLE", "NONE", "NONE",
            ),
        )
        self.assertEqual(
            got[self.g.pk],
            SaleFigures(
                self.g.pk, ZERO, ZERO, ZERO, ZERO, ZERO, ZERO, ZERO, ZERO,
                "NOT_APPLICABLE", "NONE", "NONE",
            ),
        )
        self.assertEqual(
            got[self.h.pk],
            SaleFigures(
                self.h.pk, D("100.00"), D("100.00"), ZERO, ZERO, ZERO, D("100.00"),
                ZERO, ZERO, "CLEARED", "NONE", "NONE",
            ),
        )

    def test_bulk_equals_the_single_record_functions(self):
        got = selectors.sale_figures(self.sale_ids())
        self.assertEqual(set(got), set(self.sale_ids()))
        for pk in self.sale_ids():
            figures = got[pk]
            self.assertEqual(figures.subtotal, selectors.subtotal(pk))
            self.assertEqual(figures.total, selectors.total(pk))
            self.assertEqual(figures.amount_paid, selectors.amount_paid(pk))
            self.assertEqual(figures.amount_refunded, selectors.amount_refunded(pk))
            self.assertEqual(figures.net_paid, selectors.net_paid(pk))
            self.assertEqual(figures.amount_adjusted, selectors.amount_adjusted(pk))
            self.assertEqual(figures.effective_total, selectors.effective_total(pk))
            self.assertEqual(figures.outstanding_balance, selectors.outstanding_balance(pk))
            self.assertEqual(figures.payment_status, selectors.payment_status(pk))
            self.assertEqual(figures.refund_status, selectors.refund_status(pk))
            self.assertEqual(figures.return_status, selectors.return_status(pk))

    def test_voided_rows_are_ignored(self):
        # A voided adjustment, payment and return all leave the figures as if
        # they had never happened.
        figures = selectors.sale_figures([self.b.pk])[self.b.pk]
        self.assertEqual(figures.amount_adjusted, D("50.00"))
        self.assertEqual(figures.amount_paid, D("300.00"))
        sale_return = self.b.returns.get()
        services.void_return(sale_return.pk, "wrong sale", self.manager)
        figures = selectors.sale_figures([self.b.pk])[self.b.pk]
        self.assertEqual(figures.return_status, "NONE")
        self.assertEqual(selectors.return_status(self.b.pk), "NONE")

    def test_money_has_two_places(self):
        figures = selectors.sale_figures([self.g.pk, self.f.pk])
        for one in figures.values():
            for name in ("subtotal", "total", "amount_paid", "net_paid", "outstanding_balance"):
                self.assertEqual(getattr(one, name).as_tuple().exponent, -2, name)

    def test_unknown_repeated_and_empty_ids(self):
        got = selectors.sale_figures([self.a.pk, self.a.pk, self.h.pk + 1000])
        self.assertEqual(list(got), [self.a.pk])
        self.assertEqual(selectors.sale_figures([]), {})

    def test_the_number_of_queries_does_not_grow(self):
        counts = []
        for ids in (self.sale_ids()[:1], self.sale_ids()):
            with CaptureQueriesContext(connection) as queries:
                selectors.sale_figures(ids)
            counts.append(len(queries))
        self.assertEqual(counts, [5, 5])

    def test_the_figures_cannot_be_changed(self):
        figures = selectors.sale_figures([self.a.pk])[self.a.pk]
        with self.assertRaises(Exception):
            figures.total = ZERO


class OpeningBalanceFigureTests(SalesFigureTestCase):
    def ids(self):
        return [self.owed.pk, self.voided_balance.pk]

    def test_fixed_figures(self):
        got = selectors.opening_balance_figures(self.ids())
        self.assertEqual(
            got[self.owed.pk],
            OpeningBalanceFigures(self.owed.pk, D("900.00"), D("250.00"), D("650.00"), "PARTIAL"),
        )
        self.assertEqual(
            got[self.voided_balance.pk],
            OpeningBalanceFigures(
                self.voided_balance.pk, D("75.00"), ZERO, ZERO, "NOT_APPLICABLE"
            ),
        )

    def test_unpaid_and_fully_paid(self):
        fresh = crm_services.create_customer(CustomerData(name="Femi"), self.admin)
        unpaid = services.record_opening_balance(
            fresh.pk, D("40.00"), "Excel balance", self.manager
        )
        finance_services.record_opening_balance_payment(
            self.owed.pk, D("650.00"), self.bank.pk, "BANK", self.staff
        )
        got = selectors.opening_balance_figures([unpaid.pk, self.owed.pk])
        self.assertEqual(got[unpaid.pk].payment_status, "UNPAID")
        self.assertEqual(got[self.owed.pk].payment_status, "PAID")
        self.assertEqual(got[self.owed.pk].outstanding_balance, ZERO)

    def test_bulk_equals_the_single_record_functions(self):
        got = selectors.opening_balance_figures(self.ids())
        for pk in self.ids():
            self.assertEqual(got[pk].amount_paid, selectors.opening_balance_paid(pk))
            self.assertEqual(
                got[pk].outstanding_balance, selectors.opening_balance_outstanding(pk)
            )
            self.assertEqual(
                got[pk].payment_status, selectors.opening_balance_payment_status(pk)
            )

    def test_unknown_and_empty(self):
        self.assertEqual(
            selectors.opening_balance_figures([self.owed.pk + 1000]), {}
        )
        self.assertEqual(selectors.opening_balance_figures([]), {})

    def test_the_number_of_queries_does_not_grow(self):
        extra = []
        for i in range(4):
            customer = crm_services.create_customer(
                CustomerData(name=f"Extra {i}"), self.admin
            )
            extra.append(
                services.record_opening_balance(
                    customer.pk, D("10.00"), "Excel balance", self.manager
                ).pk
            )
        counts = []
        for ids in ([self.owed.pk], self.ids() + extra):
            with CaptureQueriesContext(connection) as queries:
                selectors.opening_balance_figures(ids)
            counts.append(len(queries))
        self.assertEqual(counts, [2, 2])


class ReturnQuantityTests(SalesFigureTestCase):
    def test_fixed_figures(self):
        self.assertEqual(
            selectors.returned_quantity_many([self.item_a.pk, self.item_b.pk]),
            {self.item_a.pk: 4, self.item_b.pk: 5},
        )
        self.assertEqual(
            selectors.returnable_quantity_many([self.item_a.pk, self.item_b.pk]),
            {self.item_a.pk: 6, self.item_b.pk: 0},
        )

    def test_bulk_equals_the_single_record_functions(self):
        draft_item = SaleItem.objects.get(sale=self.f)
        cancelled_item = SaleItem.objects.get(sale=self.e)
        ids = [self.item_a.pk, self.item_b.pk, draft_item.pk, cancelled_item.pk, 999999]
        returned = selectors.returned_quantity_many(ids)
        returnable = selectors.returnable_quantity_many(ids)
        self.assertEqual(set(returned), set(ids))
        self.assertEqual(set(returnable), set(ids))
        for pk in ids:
            self.assertEqual(returned[pk], selectors.returned_quantity(pk))
            self.assertEqual(returnable[pk], selectors.returnable_quantity(pk))
        # A draft or cancelled sale has nothing returnable.
        self.assertEqual(returnable[draft_item.pk], 0)
        self.assertEqual(returnable[cancelled_item.pk], 0)

    def test_a_voided_return_stops_counting(self):
        services.void_return(self.item_a.sale.returns.get().pk, "wrong sale", self.manager)
        self.assertEqual(selectors.returned_quantity_many([self.item_a.pk]), {self.item_a.pk: 0})
        self.assertEqual(selectors.returnable_quantity_many([self.item_a.pk]), {self.item_a.pk: 10})

    def test_empty(self):
        self.assertEqual(selectors.returned_quantity_many([]), {})
        self.assertEqual(selectors.returnable_quantity_many([]), {})

    def test_the_number_of_queries_does_not_grow(self):
        every = list(SaleItem.objects.values_list("pk", flat=True))
        for function, expected in (
            (selectors.returned_quantity_many, 1),
            (selectors.returnable_quantity_many, 2),
        ):
            counts = []
            for ids in ([self.item_a.pk], every):
                with CaptureQueriesContext(connection) as queries:
                    function(ids)
                counts.append(len(queries))
            self.assertEqual(counts, [expected, expected], function.__name__)


class CustomerSalesTotalsTests(SalesFigureTestCase):
    def ids(self):
        return [
            self.customer.pk,
            self.lender.pk,
            self.voided_customer.pk,
            self.nobody.pk,
        ]

    def test_fixed_figures(self):
        got = selectors.customer_sales_totals_many(self.ids())
        # Ada: A 850 + B 450 + D 0 + H 0 (E is cancelled, F and G are drafts);
        # paid 850 + 300 + 0 + 0.
        self.assertEqual(
            got[self.customer.pk],
            CustomerSalesTotals(D("1300.00"), D("1150.00"), ZERO, ZERO),
        )
        # Bola: sale C 290.00 unpaid, an opening balance of 900.00 with 250.00 paid.
        self.assertEqual(
            got[self.lender.pk],
            CustomerSalesTotals(D("290.00"), ZERO, D("900.00"), D("250.00")),
        )
        # A voided opening balance counts as nothing.
        self.assertEqual(
            got[self.voided_customer.pk], CustomerSalesTotals(ZERO, ZERO, ZERO, ZERO)
        )
        self.assertEqual(got[self.nobody.pk], CustomerSalesTotals(ZERO, ZERO, ZERO, ZERO))

    def test_bulk_equals_the_single_record_function(self):
        got = selectors.customer_sales_totals_many(self.ids())
        self.assertEqual(set(got), set(self.ids()))
        for pk in self.ids():
            self.assertEqual(got[pk], selectors.customer_sales_totals(pk))

    def test_the_balance_equals_the_sum_of_the_sale_balances(self):
        # (total_purchases - total_paid) + (opening_owed - opening_paid) is the
        # sum of every sale's outstanding balance plus the opening balances' (§4.2).
        for pk, sale_ids in (
            (self.customer.pk, [self.a, self.b, self.d, self.e, self.f, self.g, self.h]),
            (self.lender.pk, [self.c]),
        ):
            totals = selectors.customer_sales_totals(pk)
            by_sale = sum(selectors.outstanding_balance(s.pk) for s in sale_ids)
            by_opening = ZERO
            if pk == self.lender.pk:
                by_opening = selectors.opening_balance_outstanding(self.owed.pk)
            self.assertEqual(
                (totals.total_purchases - totals.total_paid)
                + (totals.opening_owed - totals.opening_paid),
                by_sale + by_opening,
            )

    def test_every_id_is_answered_and_empty_asks_nothing(self):
        got = selectors.customer_sales_totals_many([self.nobody.pk + 1000])
        self.assertEqual(got, {self.nobody.pk + 1000: CustomerSalesTotals(ZERO, ZERO, ZERO, ZERO)})
        self.assertEqual(selectors.customer_sales_totals_many([]), {})

    def test_the_number_of_queries_does_not_grow(self):
        extra = [
            crm_services.create_customer(CustomerData(name=f"Extra {i}"), self.admin).pk
            for i in range(10)
        ]
        counts = []
        # Bola has both sales and an opening balance, so every part runs.
        for ids in ([self.lender.pk], self.ids() + extra):
            with CaptureQueriesContext(connection) as queries:
                selectors.customer_sales_totals_many(ids)
            counts.append(len(queries))
        self.assertEqual(counts, [9, 9])
