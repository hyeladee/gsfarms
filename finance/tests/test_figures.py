"""
Step 23a: the finance derived figures and their bulk versions (§1.3.2, §7.2).

The single-record functions are the definition. Each bulk function must give
exactly the same answer, in a number of queries that does not grow with the
number of records.
"""

from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from crm import services as crm_services
from crm.shapes import CustomerData
from finance import selectors, services
from finance.shapes import SalePaymentTotals
from finance.tests.test_expenses import ExpenseWorld
from sales import services as sales_services

D = Decimal
ZERO = D("0.00")


class FigureWorld(ExpenseWorld):
    """
    The expense world (bank 1,000.00 paid in, cash opened with 50.00) with
    more activity: a refund, an expense that is voided, a transfer, a payment
    that is voided, an opening balance with payments, and a second sale.
    """

    def build_world(self):
        super().build_world()
        # Bank: +1000 payment, -150 refund, -200 expense, -80 expense (voided).
        self.refund = services.record_refund(
            self.sale.pk, D("150.00"), self.bank.pk, "BANK", self.accountant
        )
        self.spend("200.00")
        voided = self.spend("80.00")
        services.void_expense(voided.pk, "typed twice", self.accountant)
        # Cash: opened with 50.00, +300 payment, 120 moved to the bank.
        self.second_sale = self.confirmed_sale(
            self.customer, self.product, self.batch, 5, "100.00"
        )
        self.pay("300.00", account=self.cash, sale=self.second_sale)
        services.execute_transfer(
            self.cash.pk, self.bank.pk, D("120.00"), self.accountant
        )
        # A payment that was voided leaves the figures as if it never happened.
        mistake = self.pay("40.00", account=self.cash, sale=self.second_sale)
        services.void_payment(mistake.pk, "wrong sale", self.accountant)
        # An account with nothing on it, and one that is closed.
        self.empty = services.create_financial_account(
            "Float", "CASH", D("12.50"), self.accountant, opening_date=self.today
        )
        # A customer with an opening balance, partly paid, one payment voided.
        self.lender = crm_services.create_customer(
            CustomerData(name="Bola"), self.admin
        )
        self.owed = sales_services.record_opening_balance(
            self.lender.pk, D("900.00"), "Excel balance", self.manager
        )
        self.owed_paid = services.record_opening_balance_payment(
            self.owed.pk, D("250.00"), self.bank.pk, "BANK", self.staff
        )
        undone = services.record_opening_balance_payment(
            self.owed.pk, D("100.00"), self.bank.pk, "BANK", self.staff
        )
        services.void_payment(undone.pk, "wrong amount", self.accountant)

    def accounts(self):
        return [self.bank.pk, self.cash.pk, self.empty.pk]


class FigureTestCase(FigureWorld, TestCase):
    def setUp(self):
        self.build_world()


class AccountBalanceTests(FigureTestCase):
    def test_fixed_figures(self):
        # Bank: 0 + 1000 - 150 - 200 - 80 + 80 (reversal) + 120 (transfer in)
        #       + 250 (opening balance payment) + 100 - 100 (voided pair) = 1,020.
        # Cash: 50 + 300 - 120 + 40 - 40 = 230.
        got = selectors.account_current_balance_many(self.accounts())
        self.assertEqual(
            got,
            {
                self.bank.pk: D("1020.00"),
                self.cash.pk: D("230.00"),
                self.empty.pk: D("12.50"),
            },
        )

    def test_bulk_equals_the_single_record_function(self):
        got = selectors.account_current_balance_many(self.accounts())
        for pk in self.accounts():
            self.assertEqual(got[pk], selectors.account_current_balance(pk))

    def test_unknown_repeated_and_empty(self):
        missing = self.empty.pk + 1000
        got = selectors.account_current_balance_many([self.bank.pk, self.bank.pk, missing])
        self.assertEqual(list(got), [self.bank.pk])
        self.assertEqual(selectors.account_current_balance_many([]), {})

    def test_the_number_of_queries_does_not_grow(self):
        extra = [
            services.create_financial_account(
                f"Extra {i}", "CASH", D("1.00"), self.accountant, opening_date=self.today
            ).pk
            for i in range(20)
        ]
        counts = []
        for ids in (self.accounts()[:1], self.accounts() + extra):
            with CaptureQueriesContext(connection) as queries:
                selectors.account_current_balance_many(ids)
            counts.append(len(queries))
        self.assertEqual(counts, [2, 2])


class SalePaymentTotalsTests(FigureTestCase):
    def test_fixed_figures(self):
        # First sale: 1000 paid, 150 refunded. Second: 300 paid (a voided 40 ignored).
        got = selectors.sale_payment_totals_many([self.sale.pk, self.second_sale.pk])
        self.assertEqual(
            got,
            {
                self.sale.pk: SalePaymentTotals(paid=D("1000.00"), refunded=D("150.00")),
                self.second_sale.pk: SalePaymentTotals(paid=D("300.00"), refunded=ZERO),
            },
        )

    def test_bulk_equals_the_single_record_functions(self):
        ids = [self.sale.pk, self.second_sale.pk]
        got = selectors.sale_payment_totals_many(ids)
        for pk in ids:
            self.assertEqual(got[pk].paid, selectors.sale_amount_paid(pk))
            self.assertEqual(got[pk].refunded, selectors.sale_amount_refunded(pk))

    def test_a_voided_refund_is_ignored(self):
        services.void_payment(self.refund.pk, "refunded in error", self.accountant)
        got = selectors.sale_payment_totals_many([self.sale.pk])[self.sale.pk]
        self.assertEqual(got, SalePaymentTotals(paid=D("1000.00"), refunded=ZERO))
        self.assertEqual(selectors.sale_amount_refunded(self.sale.pk), ZERO)

    def test_a_sale_with_no_payments_gets_zeros_and_an_empty_list_gets_nothing(self):
        other = self.confirmed_sale(self.customer, self.product, self.batch, 1, "10.00")
        got = selectors.sale_payment_totals_many([other.pk])
        self.assertEqual(got, {other.pk: SalePaymentTotals(ZERO, ZERO)})
        self.assertEqual(selectors.sale_payment_totals_many([]), {})

    def test_the_figures_are_money_with_two_places(self):
        got = selectors.sale_payment_totals_many([self.sale.pk])[self.sale.pk]
        self.assertEqual(str(got.paid), "1000.00")
        self.assertEqual(str(got.refunded), "150.00")
        empty = selectors.sale_payment_totals_many([self.sale.pk + 1000])
        self.assertEqual(str(next(iter(empty.values())).paid), "0.00")

    def test_the_number_of_queries_does_not_grow(self):
        extra = [
            self.confirmed_sale(self.customer, self.product, self.batch, 1, "10.00").pk
            for _ in range(5)
        ]
        counts = []
        for ids in ([self.sale.pk], [self.sale.pk, self.second_sale.pk] + extra):
            with CaptureQueriesContext(connection) as queries:
                selectors.sale_payment_totals_many(ids)
            counts.append(len(queries))
        self.assertEqual(counts, [1, 1])

    def test_the_totals_cannot_be_changed(self):
        got = selectors.sale_payment_totals_many([self.sale.pk])[self.sale.pk]
        with self.assertRaises(Exception):
            got.paid = ZERO


class OpeningBalancePaidTests(FigureTestCase):
    def test_fixed_figures(self):
        # 250 paid; the voided 100 is ignored.
        got = selectors.opening_balance_amount_paid_many([self.owed.pk])
        self.assertEqual(got, {self.owed.pk: D("250.00")})

    def test_bulk_equals_the_single_record_function(self):
        other = crm_services.create_customer(CustomerData(name="Chidi"), self.admin)
        unpaid = sales_services.record_opening_balance(
            other.pk, D("75.00"), "Excel balance", self.manager
        )
        ids = [self.owed.pk, unpaid.pk]
        got = selectors.opening_balance_amount_paid_many(ids)
        self.assertEqual(got[unpaid.pk], ZERO)
        for pk in ids:
            self.assertEqual(got[pk], selectors.opening_balance_amount_paid(pk))
        self.assertEqual(str(got[unpaid.pk]), "0.00")

    def test_empty(self):
        self.assertEqual(selectors.opening_balance_amount_paid_many([]), {})

    def test_the_number_of_queries_does_not_grow(self):
        counts = []
        extra = []
        for i in range(4):
            customer = crm_services.create_customer(
                CustomerData(name=f"Extra {i}"), self.admin
            )
            extra.append(
                sales_services.record_opening_balance(
                    customer.pk, D("10.00"), "Excel balance", self.manager
                ).pk
            )
        for ids in ([self.owed.pk], [self.owed.pk] + extra):
            with CaptureQueriesContext(connection) as queries:
                selectors.opening_balance_amount_paid_many(ids)
            counts.append(len(queries))
        self.assertEqual(counts, [1, 1])
