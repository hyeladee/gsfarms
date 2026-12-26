"""Step 17: record_sale_adjustment, void_sale_adjustment and their figures (§6)."""

import uuid
from decimal import Decimal
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from common.models import ImmutableRowError
from farm.models import BirdMovement
from finance import services as finance_services
from finance.models import FinancialTransaction
from sales import selectors, services
from sales.models import SaleAdjustment
from sales.shapes import ReturnLine
from sales.tests.testing import SalesTestCase

D = Decimal


class AdjustmentTestCase(SalesTestCase):
    def setUp(self):
        super().setUp()
        self.sale, self.item = self.confirmed()

    def confirmed(self):
        sale = services.create_draft_sale(self.customer.pk, self.staff)
        item = self.add_item(sale, 10, "100.00")
        return services.confirm_sale(sale.pk, self.manager), item

    def record(self, amount="200.00", reason="DISCOUNT", notes="Agreed later", user=None, sale=None, **kwargs):
        return services.record_sale_adjustment(
            (sale or self.sale).pk, D(amount), reason, notes, user or self.manager, **kwargs
        )

    def give_back(self, sale=None, item=None, qty=2):
        return services.record_return(
            (sale or self.sale).pk,
            [ReturnLine((item or self.item).pk, qty)],
            None,
            "Sick birds",
            self.manager,
        )

    def pay(self, amount):
        account = finance_services.create_financial_account("Bank", "BANK", D("0"), self.admin)
        return finance_services.record_customer_payment(
            self.sale.pk, D(amount), account.pk, "BANK", self.manager
        )

    def figures(self):
        return (
            selectors.amount_adjusted(self.sale.pk),
            selectors.outstanding_balance(self.sale.pk),
            selectors.payment_status(self.sale.pk),
        )

    def written(self):
        return (
            SaleAdjustment.objects.count(),
            AuditLog.objects.count(),
            BirdMovement.objects.count(),
            FinancialTransaction.objects.count(),
        )

    def refused(self, error, code, call):
        before = self.written()
        with self.assertRaises(error) as caught:
            call()
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.written(), before)


class RecordAdjustmentTests(AdjustmentTestCase):
    def test_it_lowers_what_is_owed_and_nothing_else(self):
        before = self.written()
        record = self.record(notes="  Agreed later  ")
        self.assertEqual(self.figures(), (D("200.00"), D("800.00"), "UNPAID"))
        self.assertEqual(
            (record.date, record.status, record.notes, record.created_by, record.sale_return),
            (today(), "POSTED", "Agreed later", self.manager, None),
        )
        after = self.written()
        self.assertEqual(after[2:], before[2:])  # no stock, no money
        self.assertEqual(after[1], before[1] + 1)

    def test_the_whole_balance_can_be_cleared_but_no_more(self):
        self.refused(Conflict, "adjustment_exceeds_balance", lambda: self.record("1000.01"))
        self.record("1000.00")
        self.assertEqual(self.figures(), (D("1000.00"), D("0.00"), "CLEARED"))
        self.refused(Conflict, "adjustment_exceeds_balance", lambda: self.record("0.01"))

    def test_payments_count_against_the_limit_both_ways(self):
        self.pay("700.00")
        self.refused(Conflict, "adjustment_exceeds_balance", lambda: self.record("300.01"))
        self.record("300.00")
        self.assertEqual(self.figures(), (D("300.00"), D("0.00"), "PAID"))
        account = finance_services.create_financial_account("Cash", "CASH", D("0"), self.admin)
        with self.assertRaises(Conflict) as caught:
            finance_services.record_customer_payment(
                self.sale.pk, D("0.01"), account.pk, "CASH", self.manager
            )
        self.assertEqual(caught.exception.code, "overpayment")

    def test_returned_birds_need_a_return_of_this_sale(self):
        self.refused(
            ValidationFailed, "return_required", lambda: self.record(reason="RETURNED_BIRDS")
        )
        given = self.give_back()
        record = self.record(reason="RETURNED_BIRDS", sale_return_id=given.pk)
        self.assertEqual(record.sale_return, given)
        other, item = self.confirmed()
        theirs = self.give_back(other, item)
        self.refused(
            NotFound, None, lambda: self.record(reason="RETURNED_BIRDS", sale_return_id=theirs.pk)
        )
        self.refused(NotFound, None, lambda: self.record(sale_return_id=999999))

    def test_a_voided_return_cannot_be_linked(self):
        given = self.give_back()
        services.void_return(given.pk, "Wrong count", self.manager)
        self.refused(Conflict, "return_voided", lambda: self.record(sale_return_id=given.pk))

    def test_other_reasons_may_link_a_return(self):
        given = self.give_back()
        self.assertEqual(self.record(sale_return_id=given.pk).sale_return, given)

    def test_bad_input(self):
        for amount in ("0", "-1", "1.001"):
            self.refused(ValidationFailed, None, lambda: self.record(amount))
        self.refused(ValidationFailed, "invalid_choice", lambda: self.record(reason="GIFT"))
        self.refused(ValidationFailed, "required", lambda: self.record(notes="  "))
        self.refused(ValidationFailed, "too_short", lambda: self.record(notes="ok"))

    def test_only_a_confirmed_sale(self):
        draft = services.create_draft_sale(self.customer.pk, self.staff)
        self.add_item(draft)
        self.refused(Conflict, "sale_not_confirmed", lambda: self.record(sale=draft))

    def test_the_same_request_key_writes_once(self):
        key = uuid.uuid4()
        first = self.record("1000.00", request_key=key)
        before = self.written()
        self.assertEqual(self.record("1000.00", request_key=key).pk, first.pk)
        self.assertEqual(self.written(), before)

    def test_only_admin_and_sales_manager(self):
        for user in (self.staff, self.accountant, self.viewer, self.farm_staff):
            self.refused(PermissionDenied, None, lambda: self.record(user=user))
        self.record(user=self.admin)

    def test_a_failed_audit_undoes_the_adjustment(self):
        before = self.written()
        with mock.patch.object(services, "log_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.record()
        self.assertEqual(self.written(), before)

    def test_database_rules_and_protection(self):
        record = self.record()
        for call in (record.save, record.delete):
            with self.assertRaises(ImmutableRowError):
                call()
        for bad in ({"amount": D("0")}, {"reason": "RETURNED_BIRDS"}):
            values = {
                "sale": self.sale, "amount": D("1"), "reason": "OTHER",
                "notes": "by hand", "date": today(), "created_by": self.admin,
            } | bad
            with self.assertRaises(IntegrityError), transaction.atomic():
                SaleAdjustment.objects.create(**values)


class VoidAdjustmentTests(AdjustmentTestCase):
    def void(self, record, reason="Wrong amount", user=None):
        return services.void_sale_adjustment(record.pk, reason, user or self.manager)

    def test_the_amount_is_owed_again_and_history_stays(self):
        keep = self.record("100.00")
        gone = self.void(self.record("200.00"))
        self.assertEqual(self.figures(), (D("100.00"), D("900.00"), "UNPAID"))
        self.assertEqual((gone.status, gone.void_reason, gone.voided_by), ("VOIDED", "Wrong amount", self.manager))
        self.assertEqual(SaleAdjustment.objects.count(), 2)
        self.assertTrue(AuditLog.objects.filter(action="VOID", entity_id=gone.pk).exists())
        self.assertEqual(SaleAdjustment.objects.get(pk=keep.pk).status, "POSTED")

    def test_only_once(self):
        record = self.record()
        self.void(record)
        self.refused(Conflict, "already_voided", lambda: self.void(record))

    def test_reason_and_missing_row(self):
        record = self.record()
        self.refused(ValidationFailed, "required", lambda: self.void(record, " "))
        self.refused(
            NotFound, None, lambda: services.void_sale_adjustment(999999, "Wrong", self.manager)
        )

    def test_only_admin_and_sales_manager(self):
        record = self.record()
        for user in (self.staff, self.accountant, self.viewer, self.farm_staff):
            self.refused(PermissionDenied, None, lambda: self.void(record, user=user))
        self.void(record, user=self.admin)

    def test_a_linked_adjustment_blocks_voiding_the_return(self):
        given = self.give_back()
        record = self.record(reason="RETURNED_BIRDS", sale_return_id=given.pk)

        def void_the_return():
            services.void_return(given.pk, "Wrong count", self.manager)

        self.refused(Conflict, "adjustment_linked", void_the_return)
        self.void(record)
        void_the_return()
        self.assertEqual(selectors.returned_quantity(self.item.pk), 0)
