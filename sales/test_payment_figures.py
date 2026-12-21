"""Step 14: the payment figures of a sale (§6.2) and the Sale row lock."""

from decimal import Decimal

from django.apps import apps
from django.db import transaction

from common.errors import NotFound
from finance.models import FinancialTransaction, Payment
from sales import selectors, services
from sales.models import Sale
from sales.shapes import SaleInfo
from sales.testing import SalesTestCase

D = Decimal


class PaymentFigureTests(SalesTestCase):
    def confirmed(self, qty=10, price="100.00"):
        sale = services.create_draft_sale(self.customer.pk, self.staff)
        self.add_item(sale, qty, price)
        return services.confirm_sale(sale.pk, self.manager)

    def put_payment(self, sale, amount, kind="PAYMENT", status="POSTED"):
        """A payment row written by hand: the money services come later or elsewhere."""
        from finance.models import FinancialAccount

        account, _ = FinancialAccount.objects.get_or_create(
            name="Test bank",
            defaults={"type": "BANK", "opening_date": sale.date},
        )
        with transaction.atomic():
            money = FinancialTransaction.objects.create(
                account=account,
                direction="IN" if kind == "PAYMENT" else "OUT",
                amount=D(amount),
                date=sale.date,
                type="CUSTOMER_PAYMENT" if kind == "PAYMENT" else "CUSTOMER_REFUND",
                created_by=self.admin,
            )
            payment = Payment.objects.create(
                sale_id=sale.pk, type=kind, financial_transaction=money,
                amount=D(amount), method="BANK", received_by=self.admin,
            )
            if status == "VOIDED":
                payment.mark_voided(user=self.admin, reason="wrong amount")
        return payment

    def test_unpaid_partial_and_paid(self):
        sale = self.confirmed()
        self.assertEqual(selectors.total(sale.pk), D("1000.00"))
        self.assertEqual(
            (selectors.amount_paid(sale.pk), selectors.outstanding_balance(sale.pk),
             selectors.payment_status(sale.pk)),
            (D("0.00"), D("1000.00"), "UNPAID"),
        )
        self.put_payment(sale, "250.00")
        self.assertEqual(
            (selectors.amount_paid(sale.pk), selectors.outstanding_balance(sale.pk),
             selectors.payment_status(sale.pk)),
            (D("250.00"), D("750.00"), "PARTIAL"),
        )
        self.put_payment(sale, "750.00")
        self.assertEqual(
            (selectors.outstanding_balance(sale.pk), selectors.payment_status(sale.pk)),
            (D("0.00"), "PAID"),
        )

    def test_a_voided_payment_counts_for_nothing(self):
        sale = self.confirmed()
        self.put_payment(sale, "400.00", status="VOIDED")
        self.assertEqual(selectors.amount_paid(sale.pk), D("0.00"))
        self.assertEqual(selectors.outstanding_balance(sale.pk), D("1000.00"))
        self.assertEqual(selectors.payment_status(sale.pk), "UNPAID")

    def test_a_refund_never_creates_a_new_debt(self):
        # Worked example of §6.2, scaled down: 1,000 sale, 1,000 paid, 200 refunded.
        sale = self.confirmed()
        self.put_payment(sale, "1000.00")
        self.put_payment(sale, "200.00", kind="REFUND")
        self.assertEqual(selectors.amount_paid(sale.pk), D("1000.00"))
        self.assertEqual(selectors.amount_refunded(sale.pk), D("200.00"))
        self.assertEqual(selectors.outstanding_balance(sale.pk), D("0.00"))
        self.assertEqual(selectors.payment_status(sale.pk), "PAID")

    def test_a_sale_that_is_not_confirmed_owes_nothing(self):
        draft = services.create_draft_sale(self.customer.pk, self.staff)
        self.add_item(draft)
        self.assertEqual(selectors.outstanding_balance(draft.pk), D("0.00"))
        self.assertEqual(selectors.payment_status(draft.pk), "NOT_APPLICABLE")
        self.assertEqual(selectors.outstanding_balance(999999), D("0.00"))
        self.assertEqual(selectors.payment_status(999999), "NOT_APPLICABLE")

    def test_the_figures_of_one_sale_ignore_the_payments_of_another(self):
        one, two = self.confirmed(), self.confirmed(5, "100.00")
        self.put_payment(one, "100.00")
        self.assertEqual(selectors.amount_paid(two.pk), D("0.00"))
        self.assertEqual(selectors.outstanding_balance(two.pk), D("500.00"))

    def test_get_sale_gives_the_facts_other_apps_may_know(self):
        sale = self.confirmed()
        self.assertEqual(
            selectors.get_sale(sale.pk),
            SaleInfo(id=sale.pk, customer_id=self.customer.pk, status="CONFIRMED", date=sale.date),
        )
        self.assertIsNone(selectors.get_sale(999999))

    def test_the_placeholder_for_adjustments_is_replaced_in_step_17(self):
        # amount_adjusted returns 0 only because SaleAdjustment does not exist
        # yet. When step 17 adds it, this test fails: make amount_adjusted read
        # the POSTED adjustments (doc §6.2), then delete this test.
        names = {model.__name__ for model in apps.get_app_config("sales").get_models()}
        self.assertNotIn("SaleAdjustment", names)
        self.assertEqual(selectors.amount_adjusted(1), D("0.00"))


class AcquireSaleLockTests(SalesTestCase):
    def test_returns_the_sale_facts_and_locks_the_row(self):
        sale = services.create_draft_sale(self.customer.pk, self.staff)
        with transaction.atomic():
            info = services.acquire_sale_lock(sale.pk)
        self.assertEqual((info.id, info.status, info.date), (sale.pk, "DRAFT", None))
        self.assertEqual(Sale.objects.get(pk=sale.pk).status, "DRAFT")

    def test_a_missing_sale_is_not_found(self):
        with transaction.atomic():
            with self.assertRaises(NotFound) as caught:
                services.acquire_sale_lock(999999)
        self.assertEqual((caught.exception.entity, caught.exception.id), ("Sale", 999999))
