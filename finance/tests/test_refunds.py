"""Step 15: record_refund and void_payment (§7.3, §2.4.7)."""

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext

from audit.models import AuditLog
from common.errors import Conflict, NotFound, ValidationFailed
from finance import selectors, services
from finance.models import FinancialTransaction, Payment
from finance.tests import test_payments
from finance.tests.test_payments import PaymentWorld
from sales import selectors as sales_selectors
from sales.models import Sale
from users import roles

D = Decimal


class RefundWorld(PaymentWorld):
    def refund(
        self, amount="100.00", account=None, method=None, user=None, sale=None, **kwargs
    ):
        account = account or self.bank
        return services.record_refund(
            (sale or self.sale).pk,
            D(amount),
            account.pk,
            method or account.type,
            user or self.manager,
            **kwargs,
        )

    def void(self, payment, reason="recorded by mistake", user=None):
        return services.void_payment(payment.pk, reason, user or self.accountant)

    def tx(self, direction, amount, kind, account=None, day=None, **kwargs):
        """A transaction written by hand, for money the later steps will move."""
        with transaction.atomic():
            return FinancialTransaction.objects.create(
                account=account or self.bank,
                direction=direction,
                amount=D(amount),
                date=day or self.today,
                type=kind,
                created_by=self.admin,
                **kwargs,
            )

    def net_paid(self, sale=None):
        sale = sale or self.sale
        return sales_selectors.amount_paid(sale.pk) - sales_selectors.amount_refunded(
            sale.pk
        )

    def days_ago(self, n):
        return self.today - timedelta(days=n)


class RefundTestCase(RefundWorld, TestCase):
    def setUp(self):
        self.build_world()


class RecordRefundTests(RefundTestCase):
    def test_a_refund_writes_a_transaction_a_payment_and_an_audit_entry(self):
        self.pay("400.00")
        before = AuditLog.objects.count()
        refund = self.refund("150.00", notes="  damaged birds ")
        refund.refresh_from_db()
        money = refund.financial_transaction
        self.assertEqual(
            (refund.sale_id, refund.type, refund.amount, refund.method),
            (self.sale.pk, "REFUND", D("150.00"), "BANK"),
        )
        self.assertEqual((refund.status, refund.received_by), ("POSTED", self.manager))
        self.assertEqual(refund.notes, "damaged birds")
        self.assertEqual(
            (money.account_id, money.direction, money.amount, money.type, money.date),
            (self.bank.pk, "OUT", D("150.00"), "CUSTOMER_REFUND", self.today),
        )
        self.assertEqual(money.created_by, self.manager)
        self.assertIsNone(money.reverses)
        self.assertEqual(AuditLog.objects.count(), before + 1)
        entry = AuditLog.objects.latest("id")
        self.assertEqual((entry.action, entry.entity_type), ("CREATE", "PAYMENT"))
        self.assertEqual((entry.entity_id, entry.user), (refund.pk, self.manager))
        self.assertEqual(
            entry.changed_values,
            {
                "sale_id": self.sale.pk,
                "type": "REFUND",
                "amount": "150.00",
                "account_id": self.bank.pk,
                "method": "BANK",
                "date": self.today.isoformat(),
                "transaction_id": money.pk,
            },
        )

    def test_the_figures_follow_the_refund(self):
        # Worked example, steps 11 to 14 (§10).
        self.pay("1000.00")
        self.refund("200.00")
        self.assertEqual(sales_selectors.amount_paid(self.sale.pk), D("1000.00"))
        self.assertEqual(sales_selectors.amount_refunded(self.sale.pk), D("200.00"))
        self.assertEqual(self.net_paid(), D("800.00"))
        # A refund never creates a new debt (§6.2): the sale is still paid.
        self.assertEqual(sales_selectors.outstanding_balance(self.sale.pk), D("0.00"))
        self.assertEqual(sales_selectors.payment_status(self.sale.pk), "PAID")
        self.assertEqual(selectors.account_current_balance(self.bank.pk), D("800.00"))

    def test_several_partial_refunds_are_allowed_until_net_paid_is_zero(self):
        self.pay("300.00")
        self.refund("100.00")
        self.refund("100.00")
        self.refund("100.00")
        self.assertEqual(self.net_paid(), D("0.00"))
        self.refused(Conflict, "refund_exceeds_paid", None, self.refund, "0.01")

    def test_a_refund_cannot_be_more_than_net_paid(self):
        self.pay("300.00")
        self.refund("100.00")
        before = self.counts()
        error = self.refused(Conflict, "refund_exceeds_paid", None, self.refund, "200.01")
        self.assertIn("200.00", error.message)
        self.assertEqual(self.counts(), before)
        self.refund("200.00")  # exactly what is left is fine

    def test_a_refund_with_nothing_paid_is_refused(self):
        self.refused(Conflict, "refund_exceeds_paid", None, self.refund, "1.00")

    def test_the_refund_does_not_move_stock_or_touch_the_sale(self):
        self.pay("100.00")
        sale_before = Sale.objects.values().get(pk=self.sale.pk)
        self.refund("100.00")
        self.assertEqual(Sale.objects.values().get(pk=self.sale.pk), sale_before)

    def test_sales_manager_accountant_and_admin_may_refund(self):
        for user in (self.manager, self.accountant, self.admin):
            with self.subTest(user=user.username):
                self.pay("10.00")
                self.assertEqual(self.refund("10.00", user=user).received_by, user)

    def test_other_roles_are_refused_and_nothing_is_written(self):
        self.pay("100.00")
        before = self.counts()
        for user in (self.staff, self.viewer, self.farm_staff):
            with self.subTest(user=user.username):
                with self.assertRaises(PermissionDenied):
                    self.refund("10.00", user=user)
        self.assertEqual(self.counts(), before)

    def test_the_amount_is_checked(self):
        self.pay("100.00")
        before = self.counts()
        cases = [
            (D("0"), "not_positive"),
            (D("-5"), "negative"),
            (D("10.001"), "too_many_decimals"),
            (10.5, "invalid_type"),
            ("10", "invalid_type"),
            (True, "invalid_type"),
        ]
        for amount, code in cases:
            with self.subTest(amount=amount):
                self.refused(
                    ValidationFailed, code, "amount", services.record_refund,
                    self.sale.pk, amount, self.bank.pk, "BANK", self.manager,
                )
        self.assertEqual(self.counts(), before)

    def test_a_draft_sale_takes_no_refund(self):
        from crm import services as crm_services  # noqa: F401  (customer exists)
        from sales import services as sales_services

        draft = sales_services.create_draft_sale(self.customer.pk, self.staff)
        self.refused(Conflict, "sale_not_confirmed", None, self.refund, "10.00", sale=draft)

    def test_a_cancelled_sale_takes_no_refund(self):
        self.pay("100.00")
        self.refund("100.00")
        # cancel_sale is built in a later step, so mark the sale by hand.
        Sale.objects.filter(pk=self.sale.pk).update(status="CANCELLED")
        self.refused(Conflict, "sale_not_confirmed", None, self.refund, "1.00")

    def test_a_missing_sale_or_account_is_not_found(self):
        with self.assertRaises(NotFound) as caught:
            services.record_refund(999999, D("10"), self.bank.pk, "BANK", self.manager)
        self.assertEqual((caught.exception.entity, caught.exception.id), ("Sale", 999999))
        self.pay("100.00")
        with self.assertRaises(NotFound) as caught:
            services.record_refund(self.sale.pk, D("10"), 999999, "BANK", self.manager)
        self.assertEqual(
            (caught.exception.entity, caught.exception.id), ("FinancialAccount", 999999)
        )

    def test_ids_must_be_whole_numbers(self):
        for sale_id, account_id, field in (
            ("1", self.bank.pk, "sale_id"),
            (self.sale.pk, None, "account_id"),
            (True, self.bank.pk, "sale_id"),
            (0, self.bank.pk, "sale_id"),
        ):
            with self.subTest(sale_id=sale_id, account_id=account_id):
                self.refused(
                    ValidationFailed, "invalid_type", field, services.record_refund,
                    sale_id, D("10"), account_id, "BANK", self.manager,
                )

    def test_an_inactive_account_pays_no_refund(self):
        spare = services.create_financial_account(
            "Spare", "POS", D("0"), self.accountant, opening_date=self.days_ago(10)
        )
        self.pay("100.00")
        services.deactivate_financial_account(spare.pk, self.accountant)
        self.refused(Conflict, "account_not_active", None, self.refund, "10.00", account=spare)

    def test_the_method_must_be_the_type_of_the_account(self):
        self.pay("100.00")
        before = self.counts()
        self.refused(ValidationFailed, "method_mismatch", "method", self.refund, "10.00", method="CASH")
        self.refused(ValidationFailed, "invalid_choice", "method", self.refund, "10.00", method="CHEQUE")
        self.assertEqual(self.counts(), before)

    def test_the_notes_are_checked(self):
        self.pay("100.00")
        self.refused(ValidationFailed, "invalid_type", "notes", self.refund, "10.00", notes=5)
        self.refused(ValidationFailed, "too_long", "notes", self.refund, "10.00", notes="x" * 2001)
        self.assertEqual(self.refund("10.00").notes, "")

    # ---- dates (§2.4.2)

    def test_the_date_defaults_to_today(self):
        self.pay("100.00")
        self.assertEqual(self.refund("10.00").financial_transaction.date, self.today)

    def test_the_date_may_not_be_in_the_future_or_too_old(self):
        self.pay("100.00")
        self.refused(
            ValidationFailed, "date_in_future", "date", self.refund, "10.00",
            date=self.today + timedelta(days=1),
        )
        self.refused(
            ValidationFailed, "date_too_old", "date", self.refund, "10.00",
            date=self.days_ago(31),
        )
        self.refused(ValidationFailed, "invalid_type", "date", self.refund, "10.00", date="2026-01-01")

    def test_the_date_may_not_be_before_the_sale_or_the_account(self):
        self.pay("100.00", date=self.sale_date)
        self.refund("10.00", date=self.sale_date)
        self.refused(
            ValidationFailed, "date_too_early", "date", self.refund, "10.00",
            date=self.sale_date - timedelta(days=1),
        )
        late = services.create_financial_account(
            "Late bank", "BANK", D("100"), self.accountant, opening_date=self.days_ago(1)
        )
        self.refused(
            ValidationFailed, "date_too_early", "date", self.refund, "10.00",
            account=late, date=self.days_ago(2),
        )

    def test_the_date_may_not_be_on_or_before_the_lock_date(self):
        self.pay("100.00", date=self.days_ago(2))
        yesterday = self.days_ago(1)
        services.set_lock_date(yesterday, "month checked", self.accountant)
        self.refused(ValidationFailed, "period_locked", "date", self.refund, "10.00", date=yesterday)
        self.refused(ValidationFailed, "period_locked", "date", self.refund, "10.00", date=self.days_ago(2))
        self.refund("10.00", date=self.today)

    def test_a_refund_cannot_be_dated_before_the_money_it_gives_back(self):
        self.pay("100.00", date=self.days_ago(1))
        before = self.counts()
        self.refused(
            Conflict, "refund_exceeds_paid", None, self.refund, "50.00",
            date=self.days_ago(2),
        )
        self.assertEqual(self.counts(), before)
        # On the day the money arrived it is fine.
        refund = self.refund("50.00", date=self.days_ago(1))
        self.assertEqual(refund.financial_transaction.date, self.days_ago(1))

    def test_an_earlier_refund_counts_when_a_later_dated_one_is_checked(self):
        self.pay("100.00", date=self.days_ago(3))
        self.pay("100.00", date=self.days_ago(1))
        self.refund("150.00", date=self.days_ago(1))
        # Net paid was 100 two days ago, 200 yesterday, 50 now: 60 is too much
        # now, and 50 is fine on any day from two days ago.
        self.refused(Conflict, "refund_exceeds_paid", None, self.refund, "60.00", date=self.days_ago(2))
        self.refund("50.00", date=self.days_ago(2))

    def test_a_voided_payment_does_not_count_in_the_daily_check(self):
        voided = self.pay("500.00", date=self.days_ago(2))
        self.pay("100.00", date=self.days_ago(1))
        self.void(voided)
        self.refused(Conflict, "refund_exceeds_paid", None, self.refund, "100.01")
        self.refund("100.00", date=self.days_ago(1))

    # ---- no overdraft (§2.4.7)

    def test_a_refund_is_refused_when_the_account_cannot_cover_it(self):
        self.pay("400.00")  # into the bank account
        before = self.counts()
        # The cash account holds 50.00, so 60.00 would overdraw it.
        self.refused(Conflict, "overdraft", None, self.refund, "60.00", account=self.cash)
        self.assertEqual(self.counts(), before)
        self.refund("50.00", account=self.cash)  # exactly the balance is fine
        self.assertEqual(selectors.account_current_balance(self.cash.pk), D("0.00"))
        self.refused(Conflict, "overdraft", None, self.refund, "0.01", account=self.cash)

    def test_the_balance_is_checked_on_every_day_up_to_today(self):
        self.pay("200.00", date=self.days_ago(2))
        self.tx("OUT", "100.00", "EXPENSE")  # today
        # 150 is available two days ago, but only 100 is left today.
        self.refused(Conflict, "overdraft", None, self.refund, "150.00", date=self.days_ago(2))
        self.refund("100.00", date=self.days_ago(2))
        self.assertEqual(selectors.account_current_balance(self.bank.pk), D("0.00"))

    def test_a_backdated_refund_cannot_spend_money_that_arrived_later(self):
        other = self.confirmed_sale(self.customer, self.product, self.batch, 1, "200.00")
        third = self.confirmed_sale(self.customer, self.product, self.batch, 1, "300.00")
        self.pay("200.00", sale=other, account=self.cash, date=self.days_ago(3))
        self.pay("100.00", date=self.days_ago(2))
        self.pay("300.00", sale=third, date=self.days_ago(1))
        # 400 is in the bank account now, but only 100 was there two days ago.
        self.refused(
            Conflict, "overdraft", None, self.refund, "150.00", sale=other,
            date=self.days_ago(2),
        )
        self.refund("150.00", sale=other, date=self.days_ago(1))

    def test_a_voided_entry_and_its_reversal_do_not_block_a_refund(self):
        self.pay("200.00", date=self.days_ago(2))
        spent = self.tx("OUT", "150.00", "EXPENSE", day=self.days_ago(1))
        self.refused(Conflict, "overdraft", None, self.refund, "100.00", date=self.days_ago(2))
        self.tx("IN", "150.00", "REVERSAL", reverses=spent)
        self.refund("200.00", date=self.days_ago(2))

    def test_a_voided_refund_gives_its_money_back_to_the_check(self):
        self.pay("100.00")
        refund = self.refund("100.00")
        self.refused(Conflict, "refund_exceeds_paid", None, self.refund, "1.00")
        self.void(refund)
        self.refund("100.00")

    # ---- request_key (§2.4.6)

    def test_the_same_request_key_posts_once(self):
        self.pay("100.00")
        key = uuid.uuid4()
        first = self.refund("100.00", request_key=key)
        before = self.counts()
        second = self.refund("100.00", request_key=str(key))
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(self.counts(), before)
        self.assertEqual(sales_selectors.amount_refunded(self.sale.pk), D("100.00"))

    def test_a_bad_request_key_is_refused(self):
        self.pay("100.00")
        self.refused(
            ValidationFailed, "invalid_request_key", "request_key", self.refund, "10.00",
            request_key="not-a-uuid",
        )

    def test_a_payment_and_a_refund_share_one_key_space(self):
        # Both are Payment rows, so one key space: a replay returns the row
        # that holds the key, whatever its type.
        key = uuid.uuid4()
        payment = self.pay("100.00", request_key=key)
        self.assertEqual(self.refund("10.00", request_key=key).pk, payment.pk)

    def test_a_failure_after_the_writes_rolls_everything_back(self):
        self.pay("100.00")
        before = self.counts()
        with mock.patch("finance.services.log_event", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.refund("10.00")
        self.assertEqual(self.counts(), before)

    def test_the_locks_are_taken_in_the_documented_order(self):
        self.pay("100.00")
        with CaptureQueriesContext(connection) as queries:
            self.refund("10.00")
        statements = [q["sql"] for q in queries.captured_queries]
        period = next(i for i, s in enumerate(statements) if "pg_advisory_xact_lock_shared" in s)
        sale = next(
            i for i, s in enumerate(statements)
            if '"sales_sale"' in s and "FOR UPDATE" in s
        )
        account = next(
            i for i, s in enumerate(statements)
            if '"finance_financialaccount"' in s and "FOR UPDATE" in s
        )
        self.assertLess(period, sale)
        self.assertLess(sale, account)


class VoidPaymentTests(RefundTestCase):
    def test_voiding_a_payment_reverses_its_money(self):
        payment = self.pay("300.00")
        original = payment.financial_transaction
        before = AuditLog.objects.count()
        result = self.void(payment, "wrong customer")
        payment.refresh_from_db()
        self.assertEqual(result.pk, payment.pk)
        self.assertEqual(
            (payment.status, payment.voided_by, payment.void_reason),
            ("VOIDED", self.accountant, "wrong customer"),
        )
        self.assertIsNotNone(payment.voided_at)
        reversal = original.reversal
        self.assertEqual(
            (reversal.account_id, reversal.direction, reversal.amount, reversal.type, reversal.date),
            (self.bank.pk, "OUT", D("300.00"), "REVERSAL", self.today),
        )
        self.assertEqual((reversal.reverses_id, reversal.created_by), (original.pk, self.accountant))
        original.refresh_from_db()
        self.assertEqual((original.amount, original.direction), (D("300.00"), "IN"))
        self.assertEqual(AuditLog.objects.count(), before + 1)
        entry = AuditLog.objects.latest("id")
        self.assertEqual((entry.action, entry.entity_type, entry.entity_id), ("VOID", "PAYMENT", payment.pk))
        self.assertEqual(
            entry.changed_values,
            {
                "status": {"from": "POSTED", "to": "VOIDED"},
                "void_reason": "wrong customer",
                "reversal_transaction_id": reversal.pk,
            },
        )

    def test_the_figures_after_a_void(self):
        payment = self.pay("300.00")
        self.void(payment)
        self.assertEqual(sales_selectors.amount_paid(self.sale.pk), D("0.00"))
        self.assertEqual(sales_selectors.outstanding_balance(self.sale.pk), D("1000.00"))
        self.assertEqual(sales_selectors.payment_status(self.sale.pk), "UNPAID")
        self.assertEqual(selectors.account_current_balance(self.bank.pk), D("0.00"))

    def test_voiding_a_refund_puts_the_money_back(self):
        # Worked example, steps 11 to 13 (§10).
        self.pay("1000.00")
        refund = self.refund("200.00")
        self.void(refund)
        original = refund.financial_transaction
        reversal = original.reversal
        self.assertEqual((reversal.direction, reversal.amount, reversal.date), ("IN", D("200.00"), self.today))
        self.assertEqual(sales_selectors.amount_refunded(self.sale.pk), D("0.00"))
        self.assertEqual(self.net_paid(), D("1000.00"))
        self.assertEqual(selectors.account_current_balance(self.bank.pk), D("1000.00"))
        self.refund("150.00")  # the correct refund
        self.assertEqual(self.net_paid(), D("850.00"))

    def test_a_payment_cannot_be_voided_while_a_refund_stands(self):
        # Worked example, steps 13 to 15 (§10).
        payment = self.pay("200.00")
        refund = self.refund("15.00")
        before = self.counts()
        self.refused(Conflict, "void_exceeds_net_paid", None, self.void, payment)
        self.assertEqual(self.counts(), before)
        self.void(refund)
        self.void(payment)
        self.assertEqual(self.net_paid(), D("0.00"))

    def test_a_payment_can_be_voided_when_the_rest_still_covers_the_refunds(self):
        first = self.pay("100.00")
        self.pay("300.00")
        self.refund("250.00")
        self.void(first)  # net_paid is 150, and the payment is 100
        self.assertEqual(self.net_paid(), D("50.00"))
        self.refused(Conflict, "void_exceeds_net_paid", None, self.void, self.sale.payments.get(amount=D("300.00")))

    def test_a_second_void_is_refused(self):
        payment = self.pay("100.00")
        self.void(payment)
        before = self.counts()
        self.refused(Conflict, "already_voided", None, self.void, payment)
        self.assertEqual(self.counts(), before)

    def test_a_sale_that_is_not_confirmed_refuses_the_void(self):
        self.pay("100.00")
        refund = self.refund("100.00")
        Sale.objects.filter(pk=self.sale.pk).update(status="CANCELLED")
        self.refused(Conflict, "sale_not_confirmed", None, self.void, refund)

    def test_the_reason_is_required(self):
        payment = self.pay("100.00")
        before = self.counts()
        for reason in (None, "", "   ", "ab", "x" * 501, 5):
            with self.subTest(reason=reason):
                with self.assertRaises(ValidationFailed) as caught:
                    services.void_payment(payment.pk, reason, self.accountant)
                self.assertEqual(caught.exception.field, "reason")
        self.assertEqual(self.counts(), before)

    def test_a_missing_payment_is_not_found(self):
        with self.assertRaises(NotFound) as caught:
            services.void_payment(999999, "mistake made", self.accountant)
        self.assertEqual((caught.exception.entity, caught.exception.id), ("Payment", 999999))

    def test_the_id_must_be_a_whole_number(self):
        for value in ("1", None, True, 0, 1.0):
            with self.subTest(value=value):
                self.refused(
                    ValidationFailed, "invalid_type", "payment_id",
                    services.void_payment, value, "mistake made", self.accountant,
                )

    def test_only_admin_and_accountant_may_void(self):
        payment = self.pay("100.00")
        before = self.counts()
        for user in (self.manager, self.staff, self.viewer, self.farm_staff):
            with self.subTest(user=user.username):
                with self.assertRaises(PermissionDenied):
                    self.void(payment, user=user)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.void(payment, user=self.admin).status, "VOIDED")
        other = self.pay("100.00")
        self.assertEqual(self.void(other, user=self.accountant).status, "VOIDED")

    def test_a_void_is_never_blocked_by_the_balance(self):
        payment = self.pay("200.00")
        self.tx("OUT", "150.00", "EXPENSE")
        self.void(payment)
        self.assertEqual(selectors.account_current_balance(self.bank.pk), D("-150.00"))

    def test_a_void_works_after_the_period_of_the_original_is_locked(self):
        payment = self.pay("100.00", date=self.days_ago(2))
        services.set_lock_date(self.days_ago(1), "month checked", self.accountant)
        self.void(payment)
        original = payment.financial_transaction
        self.assertEqual(original.date, self.days_ago(2))  # stays in its period
        self.assertEqual(original.reversal.date, self.today)  # the fix is today

    def test_a_void_works_on_an_inactive_account(self):
        self.pay("100.00")
        refund = self.refund("100.00")
        services.deactivate_financial_account(self.bank.pk, self.accountant)
        self.void(refund)
        self.assertEqual(selectors.account_current_balance(self.bank.pk), D("100.00"))

    def test_a_failure_after_the_writes_rolls_everything_back(self):
        payment = self.pay("100.00")
        before = self.counts()
        with mock.patch("finance.services.log_event", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.void(payment)
        self.assertEqual(self.counts(), before)
        payment.refresh_from_db()
        self.assertEqual(payment.status, "POSTED")

    def test_the_sale_row_is_locked_and_no_account_is_locked(self):
        payment = self.pay("100.00")
        with CaptureQueriesContext(connection) as queries:
            self.void(payment)
        statements = [q["sql"] for q in queries.captured_queries]
        locking = [s for s in statements if "FOR UPDATE" in s]
        sale = next(i for i, s in enumerate(locking) if '"sales_sale"' in s)
        pay = next(i for i, s in enumerate(locking) if '"finance_payment"' in s)
        self.assertLess(sale, pay)
        self.assertFalse(any('"finance_financialaccount"' in s for s in locking))
        # A void takes no typed date, so it takes no period lock either.
        self.assertFalse(any("pg_advisory_xact_lock" in s for s in statements))

    def test_the_ledger_shows_both_rows(self):
        payment = self.pay("100.00")
        self.void(payment)
        self.assertEqual(
            sorted(FinancialTransaction.objects.values_list("type", "direction")),
            [("CUSTOMER_PAYMENT", "IN"), ("REVERSAL", "OUT")],
        )


class SelectorTests(RefundTestCase):
    def test_lowest_balance_looks_at_every_day_end(self):
        self.tx("IN", "100.00", "CUSTOMER_PAYMENT", day=self.days_ago(5))
        self.tx("OUT", "80.00", "EXPENSE", day=self.days_ago(3))
        self.tx("IN", "30.00", "CUSTOMER_PAYMENT", day=self.days_ago(1))
        low = selectors.account_lowest_balance_since
        self.assertEqual(low(self.bank.pk, self.days_ago(6)), D("0.00"))
        self.assertEqual(low(self.bank.pk, self.days_ago(5)), D("20.00"))
        self.assertEqual(low(self.bank.pk, self.days_ago(4)), D("20.00"))
        self.assertEqual(low(self.bank.pk, self.days_ago(1)), D("50.00"))
        self.assertEqual(low(self.bank.pk, self.today), D("50.00"))

    def test_money_in_and_out_on_the_same_day_nets_out(self):
        self.tx("IN", "100.00", "CUSTOMER_PAYMENT", day=self.days_ago(2))
        self.tx("OUT", "60.00", "EXPENSE", day=self.days_ago(1))
        self.tx("IN", "60.00", "CUSTOMER_PAYMENT", day=self.days_ago(1))
        self.assertEqual(selectors.account_lowest_balance_since(self.bank.pk, self.days_ago(2)), D("100.00"))

    def test_lowest_balance_ignores_voided_entries_and_reversals(self):
        spent = self.tx("OUT", "40.00", "EXPENSE", account=self.cash, day=self.days_ago(1))
        self.tx("IN", "40.00", "REVERSAL", account=self.cash, reverses=spent)
        self.assertEqual(selectors.account_lowest_balance_since(self.cash.pk, self.days_ago(2)), D("50.00"))

    def test_lowest_balance_of_a_missing_account_is_not_found(self):
        with self.assertRaises(NotFound):
            selectors.account_lowest_balance_since(999999, self.today)

    def test_lowest_net_paid_counts_payments_up_and_refunds_down(self):
        self.pay("100.00", date=self.days_ago(3))
        self.pay("100.00", date=self.days_ago(1))
        self.refund("150.00", date=self.days_ago(1))
        low = selectors.sale_lowest_net_paid_since
        self.assertEqual(low(self.sale.pk, self.days_ago(3)), D("50.00"))
        self.assertEqual(low(self.sale.pk, self.days_ago(2)), D("50.00"))
        self.assertEqual(low(self.sale.pk, self.today), D("50.00"))
        self.assertEqual(low(self.sale.pk, self.days_ago(3) - timedelta(days=1)), D("0.00"))

    def test_lowest_net_paid_leaves_out_voided_rows_and_other_sales(self):
        voided = self.pay("100.00", date=self.days_ago(1))
        self.void(voided)
        self.assertEqual(selectors.sale_lowest_net_paid_since(self.sale.pk, self.days_ago(2)), D("0.00"))
        self.pay("70.00", date=self.days_ago(1))
        self.assertEqual(selectors.sale_lowest_net_paid_since(self.sale.pk, self.today), D("70.00"))


class RoleTests(RefundTestCase):
    def held(self, role):
        return {
            f"{p.content_type.app_label}.{p.codename}"
            for p in Group.objects.get(name=role).permissions.all()
        }

    def test_who_may_refund(self):
        for role in (roles.ADMIN, roles.SALES_MANAGER, roles.ACCOUNTANT):
            with self.subTest(role=role):
                self.assertIn("finance.record_refund", self.held(role))
        for role in (roles.SALES_STAFF, roles.VIEWER, roles.FARM_MANAGER, roles.FARM_STAFF):
            with self.subTest(role=role):
                self.assertNotIn("finance.record_refund", self.held(role))

    def test_who_may_void_a_payment(self):
        for role in (roles.ADMIN, roles.ACCOUNTANT):
            with self.subTest(role=role):
                self.assertIn("finance.void_payment", self.held(role))
        for role in (
            roles.SALES_MANAGER, roles.SALES_STAFF, roles.VIEWER,
            roles.FARM_MANAGER, roles.FARM_STAFF,
        ):
            with self.subTest(role=role):
                self.assertNotIn("finance.void_payment", self.held(role))

    def test_a_role_that_may_refund_or_void_may_also_look_at_payments(self):
        for role in (roles.ADMIN, roles.SALES_MANAGER, roles.ACCOUNTANT):
            self.assertIn("finance.view_payment", self.held(role))


class RefundConcurrencyTests(RefundWorld, TransactionTestCase):
    """Real connections, as separate web requests would be (principle 7)."""

    run_threads = test_payments.ConcurrencyTests.run_threads

    def setUp(self):
        self.build_world()

    def paid_sale(self, amount="100.00", account=None):
        sale = self.confirmed_sale(self.customer, self.product, self.batch, 1, "100.00")
        self.pay(amount, sale=sale, account=account)
        return sale

    def test_two_refunds_cannot_both_take_the_last_of_what_was_paid(self):
        for _ in range(5):
            sale = self.paid_sale()
            results = self.run_threads(
                lambda: self.refund("100.00", sale=sale),
                lambda: self.refund("100.00", sale=sale),
            )
            self.assertEqual(sorted(kind for kind, _ in results), ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertIsInstance(error, Conflict)
            self.assertEqual(error.code, "refund_exceeds_paid")
            self.assertEqual(sales_selectors.amount_refunded(sale.pk), D("100.00"))

    def test_two_refunds_cannot_both_spend_the_same_money_in_an_account(self):
        # The cash account holds 50.00. Two sales, each paid in the bank
        # account, each refunded 50.00 from the cash account at once.
        for _ in range(4):
            first, second = self.paid_sale("50.00"), self.paid_sale("50.00")
            results = self.run_threads(
                lambda: self.refund("50.00", sale=first, account=self.cash),
                lambda: self.refund("50.00", sale=second, account=self.cash),
            )
            kinds = sorted(kind for kind, _ in results)
            self.assertEqual(kinds.count("ok"), 1, results)
            error = next(value for kind, value in results if kind == "error")
            self.assertEqual(error.code, "overdraft")
            self.assertGreaterEqual(selectors.account_current_balance(self.cash.pk), D("0.00"))
            # Put the 50.00 back so the next round starts the same.
            self.tx("IN", "50.00", "TRANSFER", account=self.cash)

    def test_a_refund_and_a_void_of_the_payment_never_both_succeed(self):
        for _ in range(5):
            sale = self.confirmed_sale(self.customer, self.product, self.batch, 1, "100.00")
            payment = self.pay("100.00", sale=sale)
            results = self.run_threads(
                lambda: self.refund("100.00", sale=sale),
                lambda: self.void(payment),
            )
            kinds = sorted(kind for kind, _ in results)
            self.assertEqual(kinds, ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertIn(error.code, {"void_exceeds_net_paid", "refund_exceeds_paid"})
            self.assertGreaterEqual(self.net_paid(sale), D("0.00"))

    def test_two_voids_of_the_same_payment_make_one_reversal(self):
        for _ in range(5):
            sale = self.paid_sale()
            payment = sale.payments.get()
            results = self.run_threads(
                lambda: self.void(payment), lambda: self.void(payment)
            )
            self.assertEqual(sorted(kind for kind, _ in results), ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertEqual(error.code, "already_voided")
            self.assertEqual(
                FinancialTransaction.objects.filter(
                    type="REVERSAL", reverses=payment.financial_transaction
                ).count(),
                1,
            )
            self.assertEqual(
                AuditLog.objects.filter(action="VOID", entity_id=payment.pk).count(), 1
            )

    def test_the_same_request_key_sent_twice_at_once_refunds_once(self):
        for _ in range(5):
            sale = self.paid_sale()
            key = uuid.uuid4()
            results = self.run_threads(
                lambda: self.refund("100.00", sale=sale, request_key=key),
                lambda: self.refund("100.00", sale=sale, request_key=key),
            )
            self.assertEqual([kind for kind, _ in results], ["ok", "ok"], results)
            self.assertEqual(results[0][1].pk, results[1][1].pk)
            self.assertEqual(sale.payments.filter(type="REFUND").count(), 1)
