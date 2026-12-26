"""
Step 23c: the customer derived figures and their bulk version (§1.3.2, §4.2).

The single-record function is the definition. The bulk function must give
exactly the same answers, in a number of queries that does not grow with the
number of customers.
"""

from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext

from common.errors import NotFound
from crm import selectors
from crm import services as crm_services
from crm.shapes import CustomerData, CustomerFigures
from sales import selectors as sales_selectors
from sales.tests.test_figures import SalesFigureTestCase

D = Decimal
ZERO = D("0.00")


class CustomerFigureTests(SalesFigureTestCase):
    def ids(self):
        return [
            self.customer.pk,
            self.lender.pk,
            self.voided_customer.pk,
            self.nobody.pk,
        ]

    def test_fixed_figures(self):
        got = selectors.customer_figures_many(self.ids())
        # Ada: bought 1,300.00 after refunds and adjustments, paid 1,150.00.
        self.assertEqual(
            got[self.customer.pk],
            CustomerFigures(
                self.customer.pk,
                total_purchases=D("1300.00"),
                total_paid=D("1150.00"),
                sales_balance=D("150.00"),
                opening_owed=ZERO,
                opening_paid=ZERO,
                opening_balance=ZERO,
                outstanding_balance=D("150.00"),
            ),
        )
        # Bola: one unpaid sale of 290.00, and an opening balance of 900.00
        # with 250.00 paid: 290.00 + 650.00 owed in all.
        self.assertEqual(
            got[self.lender.pk],
            CustomerFigures(
                self.lender.pk,
                total_purchases=D("290.00"),
                total_paid=ZERO,
                sales_balance=D("290.00"),
                opening_owed=D("900.00"),
                opening_paid=D("250.00"),
                opening_balance=D("650.00"),
                outstanding_balance=D("940.00"),
            ),
        )
        # A voided opening balance, and a customer with nothing, owe nothing.
        for pk in (self.voided_customer.pk, self.nobody.pk):
            self.assertEqual(
                got[pk], CustomerFigures(pk, ZERO, ZERO, ZERO, ZERO, ZERO, ZERO, ZERO)
            )

    def test_the_balance_is_the_sum_of_the_sale_and_opening_balances(self):
        # §4.2: the customer's balance is every sale's outstanding balance plus
        # every opening balance's, worked out here one record at a time.
        by_sale = sum(
            sales_selectors.outstanding_balance(s.pk)
            for s in (self.a, self.b, self.d, self.e, self.f, self.g, self.h)
        )
        self.assertEqual(
            selectors.customer_figures(self.customer.pk).outstanding_balance, by_sale
        )
        self.assertEqual(
            selectors.customer_figures(self.lender.pk).outstanding_balance,
            sales_selectors.outstanding_balance(self.c.pk)
            + sales_selectors.opening_balance_outstanding(self.owed.pk),
        )

    def test_bulk_equals_the_single_record_function(self):
        got = selectors.customer_figures_many(self.ids())
        self.assertEqual(set(got), set(self.ids()))
        for pk in self.ids():
            self.assertEqual(got[pk], selectors.customer_figures(pk))

    def test_a_new_payment_lowers_the_balance(self):
        before = selectors.customer_figures(self.lender.pk).outstanding_balance
        self.pay("100.00", sale=self.c)
        after = selectors.customer_figures(self.lender.pk)
        self.assertEqual(after.outstanding_balance, before - D("100.00"))
        self.assertEqual(after.total_paid, D("100.00"))
        self.assertEqual(
            selectors.customer_figures_many([self.lender.pk])[self.lender.pk], after
        )

    def test_an_unknown_customer(self):
        missing = self.nobody.pk + 1000
        with self.assertRaises(NotFound):
            selectors.customer_figures(missing)
        self.assertEqual(selectors.customer_figures_many([missing]), {})

    def test_repeated_and_empty_ids(self):
        got = selectors.customer_figures_many([self.customer.pk, self.customer.pk])
        self.assertEqual(list(got), [self.customer.pk])
        self.assertEqual(selectors.customer_figures_many([]), {})

    def test_the_number_of_queries_does_not_grow(self):
        extra = [
            crm_services.create_customer(CustomerData(name=f"Extra {i}"), self.admin).pk
            for i in range(10)
        ]
        counts = []
        # Bola has sales and an opening balance, so every part runs.
        for ids in ([self.lender.pk], self.ids() + extra):
            with CaptureQueriesContext(connection) as queries:
                selectors.customer_figures_many(ids)
            counts.append(len(queries))
        self.assertEqual(counts, [10, 10])

    def test_the_figures_cannot_be_changed(self):
        figures = selectors.customer_figures(self.customer.pk)
        with self.assertRaises(Exception):
            figures.outstanding_balance = ZERO
