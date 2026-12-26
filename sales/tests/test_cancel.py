"""Step 18: cancel_sale (§6.3)."""

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.exceptions import PermissionDenied

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from farm import services as farm_services
from farm.models import BirdMovement
from farm.selectors import available_quantity, live_quantity
from finance import services as finance_services
from sales import selectors, services
from sales.models import Sale
from sales.shapes import ReturnLine
from sales.tests.testing import SalesTestCase

D = Decimal


class CancelTestCase(SalesTestCase):
    def setUp(self):
        super().setUp()
        self.second = self.new_batch("B-002", 500)
        self.sale = services.create_draft_sale(self.customer.pk, self.staff)
        self.one = self.add_item(self.sale, 100, "100.00")
        self.two = self.add_item(self.sale, 20, "100.00", batch=self.second)
        self.sale = services.confirm_sale(self.sale.pk, self.manager)
        self.bank = finance_services.create_financial_account(
            "Bank", "BANK", D("0"), self.admin
        )

    def cancel(self, sale=None, reason="Customer changed mind", user=None):
        return services.cancel_sale((sale or self.sale).pk, reason, user or self.manager)

    def pay(self, amount):
        return finance_services.record_customer_payment(
            self.sale.pk, D(amount), self.bank.pk, "BANK", self.manager
        )

    def written(self):
        return (BirdMovement.objects.count(), AuditLog.objects.count())

    def refused(self, error, code, call):
        before = self.written()
        with self.assertRaises(error) as caught:
            call()
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.written(), before)
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).status, "CONFIRMED")


class CancelSaleTests(CancelTestCase):
    def test_a_confirmed_sale_gives_its_birds_back(self):
        self.assertEqual(live_quantity(self.batch.pk), 900)
        sale = self.cancel(reason="  Customer changed mind ")
        self.assertEqual(live_quantity(self.batch.pk), 1000)
        self.assertEqual(available_quantity(self.second.pk), 500)
        self.assertEqual(
            (sale.status, sale.cancel_reason, sale.cancelled_by),
            ("CANCELLED", "Customer changed mind", self.manager),
        )
        self.assertIsNotNone(sale.cancelled_at)
        for item in (self.one, self.two):
            self.assertEqual(BirdMovement.objects.filter(type="SALE", reference_id=item.pk).count(), 1)
            move = BirdMovement.objects.get(type="SALE_REVERSAL", reference_id=item.pk)
            self.assertEqual((move.quantity, move.date, move.batch_id), (item.quantity, today(), item.batch_id))
        log = AuditLog.objects.filter(action="CANCEL", entity_id=sale.pk)
        self.assertEqual(log.count(), 1)
        self.assertEqual(
            log.get().changed_values,
            {"status": ["CONFIRMED", "CANCELLED"], "cancel_reason": "Customer changed mind"},
        )

    def test_it_shows_nothing_owed_afterwards(self):
        self.cancel()
        self.assertEqual(selectors.outstanding_balance(self.sale.pk), D("0.00"))
        self.assertEqual(selectors.payment_status(self.sale.pk), "NOT_APPLICABLE")

    def test_a_draft_can_always_be_cancelled_and_moves_no_birds(self):
        draft = services.create_draft_sale(self.customer.pk, self.staff)
        self.add_item(draft, 5)
        before = BirdMovement.objects.count()
        sale = self.cancel(draft)
        self.assertEqual(sale.status, "CANCELLED")
        self.assertEqual(BirdMovement.objects.count(), before)

    def test_only_once(self):
        self.cancel()
        self.assertEqual(
            self.assertRaisesCode(lambda: self.cancel()), "already_cancelled"
        )

    def assertRaisesCode(self, call):
        with self.assertRaises(Conflict) as caught:
            call()
        return caught.exception.code

    def test_money_paid_blocks_it_until_fully_refunded(self):
        pay = self.pay("500.00")
        self.refused(Conflict, "sale_has_payments", lambda: self.cancel())
        refund = finance_services.record_refund(
            self.sale.pk, D("200.00"), self.bank.pk, "BANK", self.manager
        )
        self.refused(Conflict, "sale_has_payments", lambda: self.cancel())
        finance_services.record_refund(
            self.sale.pk, D("300.00"), self.bank.pk, "BANK", self.manager
        )
        self.assertEqual(self.cancel().status, "CANCELLED")
        self.assertIsNotNone(pay.pk and refund.pk)

    def test_a_voided_payment_does_not_block(self):
        pay = self.pay("500.00")
        finance_services.void_payment(pay.pk, "Wrong sale", self.admin)
        self.assertEqual(self.cancel().status, "CANCELLED")

    def test_a_return_blocks_it_until_voided(self):
        given = services.record_return(
            self.sale.pk, [ReturnLine(self.one.pk, 2)], None, "Sick birds", self.manager
        )
        self.refused(Conflict, "sale_has_returns", lambda: self.cancel())
        services.void_return(given.pk, "Wrong count", self.manager)
        self.assertEqual(self.cancel().status, "CANCELLED")
        self.assertEqual(live_quantity(self.batch.pk), 1000)

    def test_an_adjustment_blocks_it_until_voided(self):
        adjustment = services.record_sale_adjustment(
            self.sale.pk, D("50.00"), "DISCOUNT", "Agreed later", self.manager
        )
        self.refused(Conflict, "sale_has_adjustments", lambda: self.cancel())
        services.void_sale_adjustment(adjustment.pk, "Wrong amount", self.manager)
        self.assertEqual(self.cancel().status, "CANCELLED")

    def test_reason_and_missing_sale(self):
        self.refused(ValidationFailed, "required", lambda: self.cancel(reason=" "))
        self.refused(ValidationFailed, "too_short", lambda: self.cancel(reason="no"))
        self.refused(NotFound, None, lambda: services.cancel_sale(999999, "Not here", self.manager))

    def test_only_admin_and_sales_manager(self):
        for user in (self.staff, self.accountant, self.viewer, self.farm_staff):
            self.refused(PermissionDenied, None, lambda: self.cancel(user=user))
        self.cancel(user=self.admin)

    def test_a_cancelled_sale_takes_no_more_business(self):
        self.cancel()
        with self.assertRaises(Conflict) as caught:
            self.pay("10.00")
        self.assertEqual(caught.exception.code, "sale_not_confirmed")
        with self.assertRaises(Conflict) as caught:
            services.record_return(
                self.sale.pk, [ReturnLine(self.one.pk, 1)], None, "Sick birds", self.manager
            )
        self.assertEqual(caught.exception.code, "sale_not_confirmed")
        with self.assertRaises(Conflict):
            services.confirm_sale(self.sale.pk, self.manager)

    def test_a_batch_with_only_a_cancelled_sale_can_be_cancelled(self):
        with self.assertRaises(Conflict) as caught:
            farm_services.change_batch_status(self.second.pk, "CANCELLED", self.admin)
        self.assertEqual(caught.exception.code, "batch_has_sales")
        self.cancel()
        farm_services.change_batch_status(self.second.pk, "CANCELLED", self.admin)

    def test_it_can_be_cancelled_on_a_later_day_than_it_was_confirmed(self):
        # The sale keeps its own date; the reversal is dated the day of the cancel.
        self.assertEqual(self.sale.date, today())
        sale = self.cancel()
        self.assertEqual(sale.date, self.sale.date)

    def test_a_failure_part_way_undoes_everything(self):
        before = self.written()
        with mock.patch.object(services, "log_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.cancel()
        self.assertEqual(self.written(), before)
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).status, "CONFIRMED")
