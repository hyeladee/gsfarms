"""Step 14: FinancialTransaction, Payment and record_customer_payment (§7.1, §7.3)."""

import threading
import uuid
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import IntegrityError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from common.models import ImmutableRowError
from crm import services as crm_services
from crm.shapes import CustomerData
from farm import services as farm_services
from finance import selectors, services
from finance.models import FinancialAccount, FinancialTransaction, Payment
from finance.tests.testing import make_user
from sales import selectors as sales_selectors
from sales import services as sales_services
from users import roles

D = Decimal


class PaymentWorld:
    """A confirmed sale of 1,000.00 dated 3 days ago, and two open accounts."""

    def build_world(self):
        call_command("setup_roles", stdout=StringIO())
        self.today = today()
        self.admin = make_user("admin", roles.ADMIN)
        self.accountant = make_user("accountant", roles.ACCOUNTANT)
        self.manager = make_user("salesmanager", roles.SALES_MANAGER)
        self.staff = make_user("salesstaff", roles.SALES_STAFF)
        self.viewer = make_user("viewer", roles.VIEWER)
        self.farm_staff = make_user("farmstaff", roles.FARM_STAFF)
        customer = crm_services.create_customer(CustomerData(name="Ada"), self.admin)
        product = farm_services.create_product("Broiler", self.admin, sku="BR-01")
        batch = farm_services.create_batch(
            product.pk, "B-001", 1000, self.today - timedelta(days=40), self.admin
        )
        self.sale_date = self.today - timedelta(days=3)
        self.sale = self.confirmed_sale(customer, product, batch, 10, "100.00")
        self.customer, self.product, self.batch = customer, product, batch
        self.bank = services.create_financial_account(
            "Bank", "BANK", D("0"), self.accountant, opening_date=self.today - timedelta(days=10)
        )
        self.cash = services.create_financial_account(
            "Cash", "CASH", D("50.00"), self.accountant, opening_date=self.today - timedelta(days=10)
        )

    def confirmed_sale(self, customer, product, batch, qty, price):
        sale = sales_services.create_draft_sale(customer.pk, self.staff)
        sales_services.add_sale_item(
            sale.pk, product.pk, batch.pk, qty, D(price), self.staff
        )
        return sales_services.confirm_sale(sale.pk, self.manager, self.sale_date)

    def pay(self, amount="100.00", account=None, method=None, user=None, sale=None, **kwargs):
        account = account or self.bank
        return services.record_customer_payment(
            (sale or self.sale).pk,
            D(amount),
            account.pk,
            method or account.type,
            user or self.staff,
            **kwargs,
        )

    def refused(self, error, code, field=None, function=None, *args, **kwargs):
        with self.assertRaises(error) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        if error is ValidationFailed:
            self.assertEqual(caught.exception.field, field)
        return caught.exception

    def counts(self):
        return (
            FinancialTransaction.objects.count(),
            Payment.objects.count(),
            AuditLog.objects.count(),
        )


class PaymentTestCase(PaymentWorld, TestCase):
    def setUp(self):
        self.build_world()


class RecordPaymentTests(PaymentTestCase):
    def test_a_payment_writes_a_transaction_a_payment_and_an_audit_entry(self):
        before = AuditLog.objects.count()
        payment = self.pay("400.00")
        payment.refresh_from_db()
        money = payment.financial_transaction
        self.assertEqual(
            (payment.sale_id, payment.type, payment.amount, payment.method),
            (self.sale.pk, "PAYMENT", D("400.00"), "BANK"),
        )
        self.assertEqual((payment.status, payment.received_by), ("POSTED", self.staff))
        self.assertEqual(
            (money.account_id, money.direction, money.amount, money.type, money.date),
            (self.bank.pk, "IN", D("400.00"), "CUSTOMER_PAYMENT", self.today),
        )
        self.assertEqual(money.created_by, self.staff)
        self.assertIsNone(money.reverses)
        self.assertEqual(AuditLog.objects.count(), before + 1)
        entry = AuditLog.objects.latest("id")
        self.assertEqual((entry.action, entry.entity_type), ("CREATE", "PAYMENT"))
        self.assertEqual((entry.entity_id, entry.user), (payment.pk, self.staff))
        self.assertEqual(
            entry.changed_values,
            {
                "sale_id": self.sale.pk,
                "type": "PAYMENT",
                "amount": "400.00",
                "account_id": self.bank.pk,
                "method": "BANK",
                "date": self.today.isoformat(),
                "transaction_id": money.pk,
            },
        )

    def test_the_figures_follow_the_payments(self):
        self.assertEqual(sales_selectors.outstanding_balance(self.sale.pk), D("1000.00"))
        self.assertEqual(sales_selectors.payment_status(self.sale.pk), "UNPAID")
        self.pay("400.00")
        self.assertEqual(sales_selectors.amount_paid(self.sale.pk), D("400.00"))
        self.assertEqual(sales_selectors.outstanding_balance(self.sale.pk), D("600.00"))
        self.assertEqual(sales_selectors.payment_status(self.sale.pk), "PARTIAL")
        self.assertEqual(selectors.account_current_balance(self.bank.pk), D("400.00"))
        self.pay("600.00", account=self.cash)
        self.assertEqual(sales_selectors.outstanding_balance(self.sale.pk), D("0.00"))
        self.assertEqual(sales_selectors.payment_status(self.sale.pk), "PAID")
        self.assertEqual(selectors.account_current_balance(self.cash.pk), D("650.00"))

    def test_sales_staff_sales_manager_and_admin_may_record_a_payment(self):
        for user in (self.staff, self.manager, self.admin):
            with self.subTest(user=user.username):
                self.assertEqual(self.pay("10.00", user=user).received_by, user)

    def test_other_roles_are_refused_and_nothing_is_written(self):
        before = self.counts()
        for user in (self.accountant, self.viewer, self.farm_staff):
            with self.subTest(user=user.username):
                with self.assertRaises(PermissionDenied):
                    self.pay("10.00", user=user)
        self.assertEqual(self.counts(), before)

    def test_the_amount_is_checked(self):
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
                    ValidationFailed,
                    code,
                    "amount",
                    services.record_customer_payment,
                    self.sale.pk,
                    amount,
                    self.bank.pk,
                    "BANK",
                    self.staff,
                )
        self.assertEqual(self.counts(), before)

    def test_a_payment_cannot_be_more_than_is_owed(self):
        self.pay("900.00")
        before = self.counts()
        error = self.refused(Conflict, "overpayment", None, self.pay, "100.01")
        self.assertIn("100.00", error.message)
        self.assertEqual(self.counts(), before)
        # Exactly what is owed is fine.
        self.pay("100.00")
        self.refused(Conflict, "overpayment", None, self.pay, "0.01")

    def test_a_draft_sale_takes_no_payment(self):
        draft = sales_services.create_draft_sale(self.customer.pk, self.staff)
        self.refused(Conflict, "sale_not_confirmed", None, self.pay, "10.00", sale=draft)

    def test_a_missing_sale_or_account_is_not_found(self):
        with self.assertRaises(NotFound) as caught:
            services.record_customer_payment(999999, D("10"), self.bank.pk, "BANK", self.staff)
        self.assertEqual((caught.exception.entity, caught.exception.id), ("Sale", 999999))
        with self.assertRaises(NotFound) as caught:
            services.record_customer_payment(self.sale.pk, D("10"), 999999, "BANK", self.staff)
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
                    ValidationFailed,
                    "invalid_type",
                    field,
                    services.record_customer_payment,
                    sale_id,
                    D("10"),
                    account_id,
                    "BANK",
                    self.staff,
                )

    def test_an_inactive_account_takes_no_payment(self):
        # The cash account holds 50.00, so empty it first: only an empty account
        # can be deactivated.
        empty = services.create_financial_account(
            "Spare", "POS", D("0"), self.accountant, opening_date=self.today - timedelta(days=10)
        )
        services.deactivate_financial_account(empty.pk, self.accountant)
        self.refused(Conflict, "account_not_active", None, self.pay, "10.00", account=empty)

    def test_the_method_must_be_the_type_of_the_account(self):
        before = self.counts()
        self.refused(ValidationFailed, "method_mismatch", "method", self.pay, "10.00", method="CASH")
        self.refused(ValidationFailed, "invalid_choice", "method", self.pay, "10.00", method="CHEQUE")
        self.refused(
            ValidationFailed, "invalid_choice", "method",
            services.record_customer_payment,
            self.sale.pk, D("10.00"), self.bank.pk, None, self.staff,
        )
        self.assertEqual(self.counts(), before)

    # ---- dates (§2.4.2)

    def test_the_date_defaults_to_today_and_may_be_up_to_30_days_back(self):
        self.assertEqual(self.pay("10.00").financial_transaction.date, self.today)
        # The sale is 3 days old, so the 30-day limit is tested on an old sale.
        old = self.old_sale()
        old_day = self.today - timedelta(days=30)
        account = services.create_financial_account(
            "Old bank", "BANK", D("0"), self.accountant, opening_date=old_day - timedelta(days=5)
        )
        payment = self.pay("10.00", account=account, sale=old, date=old_day)
        self.assertEqual(payment.financial_transaction.date, old_day)

    def old_sale(self):
        sale = sales_services.create_draft_sale(self.customer.pk, self.staff)
        sales_services.add_sale_item(
            sale.pk, self.product.pk, self.batch.pk, 1, D("100.00"), self.staff
        )
        return sales_services.confirm_sale(
            sale.pk, self.manager, self.today - timedelta(days=30)
        )

    def test_the_date_may_not_be_in_the_future_or_too_old(self):
        before = self.counts()
        self.refused(
            ValidationFailed, "date_in_future", "date", self.pay, "10.00",
            date=self.today + timedelta(days=1),
        )
        self.refused(
            ValidationFailed, "date_too_old", "date", self.pay, "10.00",
            date=self.today - timedelta(days=31),
        )
        self.refused(ValidationFailed, "invalid_type", "date", self.pay, "10.00", date="2026-01-01")
        self.assertEqual(self.counts(), before)

    def test_the_date_may_not_be_before_the_sale(self):
        self.pay("10.00", date=self.sale_date)
        self.refused(
            ValidationFailed, "date_too_early", "date", self.pay, "10.00",
            date=self.sale_date - timedelta(days=1),
        )

    def test_the_date_may_not_be_before_the_account_opened(self):
        late = services.create_financial_account(
            "Late bank", "BANK", D("0"), self.accountant, opening_date=self.today - timedelta(days=1)
        )
        self.pay("10.00", account=late, date=self.today - timedelta(days=1))
        self.refused(
            ValidationFailed, "date_too_early", "date", self.pay, "10.00",
            account=late, date=self.today - timedelta(days=2),
        )

    def test_the_date_may_not_be_on_or_before_the_lock_date(self):
        yesterday = self.today - timedelta(days=1)
        services.set_lock_date(yesterday, "month checked", self.accountant)
        self.refused(ValidationFailed, "period_locked", "date", self.pay, "10.00", date=yesterday)
        self.refused(
            ValidationFailed, "period_locked", "date", self.pay, "10.00",
            date=yesterday - timedelta(days=1),
        )
        self.assertEqual(self.pay("10.00", date=self.today).financial_transaction.date, self.today)

    # ---- request_key (§2.4.6)

    def test_the_same_request_key_posts_once(self):
        key = uuid.uuid4()
        first = self.pay("100.00", request_key=key)
        before = self.counts()
        second = self.pay("100.00", request_key=str(key))
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(self.counts(), before)
        self.assertEqual(sales_selectors.amount_paid(self.sale.pk), D("100.00"))
        first.refresh_from_db()
        self.assertEqual(first.request_key, key)

    def test_a_replay_returns_the_payment_even_when_it_would_now_be_refused(self):
        key = uuid.uuid4()
        first = self.pay("1000.00", request_key=key)
        self.assertEqual(self.pay("1000.00", request_key=key).pk, first.pk)

    def test_a_bad_request_key_is_refused(self):
        self.refused(
            ValidationFailed, "invalid_request_key", "request_key", self.pay, "10.00",
            request_key="not-a-uuid",
        )

    def test_different_keys_make_different_payments(self):
        self.pay("10.00", request_key=uuid.uuid4())
        self.pay("10.00", request_key=uuid.uuid4())
        self.assertEqual(Payment.objects.count(), 2)

    # ---- a failed call undoes everything

    def test_a_failure_after_the_writes_rolls_everything_back(self):
        from unittest import mock

        before = self.counts()
        with mock.patch("finance.services.log_event", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.pay("10.00")
        self.assertEqual(self.counts(), before)

    # ---- the account services see the payment

    def test_an_account_with_a_transaction_keeps_its_opening_figures(self):
        self.pay("10.00")
        self.assertTrue(selectors.account_has_transactions(self.bank.pk))
        self.assertFalse(selectors.account_has_transactions(self.cash.pk))
        self.refused(
            Conflict, "account_has_transactions", None,
            services.update_financial_account, self.bank.pk, {"opening_balance": D("5")}, self.accountant,
        )

    def test_an_account_holding_a_payment_cannot_be_deactivated(self):
        self.pay("10.00")
        self.refused(
            Conflict, "account_balance_not_zero", None,
            services.deactivate_financial_account, self.bank.pk, self.accountant,
        )


class LockOrderTests(PaymentTestCase):
    def test_the_locks_are_taken_in_the_documented_order(self):
        # §2.1, principle 7: period lock, then the Sale row, then the account.
        with CaptureQueriesContext(connection) as queries:
            self.pay("10.00")
        statements = [q["sql"] for q in queries.captured_queries]

        def first(fragment):
            return next(i for i, sql in enumerate(statements) if fragment in sql)

        period = first("pg_advisory_xact_lock_shared")
        sale = next(
            i for i, sql in enumerate(statements)
            if '"sales_sale"' in sql and "FOR UPDATE" in sql
        )
        account = next(
            i for i, sql in enumerate(statements)
            if '"finance_financialaccount"' in sql and "FOR UPDATE" in sql
        )
        self.assertLess(period, sale)
        self.assertLess(sale, account)


class DatabaseRuleTests(PaymentTestCase):
    def make_tx(self, **kwargs):
        fields = dict(
            account=self.bank,
            direction="IN",
            amount=D("10.00"),
            date=self.today,
            type="CUSTOMER_PAYMENT",
            created_by=self.admin,
        )
        fields.update(kwargs)
        with transaction.atomic():
            return FinancialTransaction.objects.create(**fields)

    def test_a_good_row_is_accepted(self):
        self.make_tx()
        self.make_tx(direction="OUT", type="EXPENSE")
        self.make_tx(direction="OUT", type="CUSTOMER_REFUND")
        self.make_tx(direction="OUT", type="TRANSFER")
        self.make_tx(direction="IN", type="TRANSFER")

    def test_the_amount_must_be_above_zero(self):
        for amount in (D("0"), D("-1")):
            with self.subTest(amount=amount):
                with self.assertRaises(IntegrityError):
                    self.make_tx(amount=amount)

    def test_direction_and_type_go_together(self):
        for direction, kind in (
            ("OUT", "CUSTOMER_PAYMENT"),
            ("IN", "CUSTOMER_REFUND"),
            ("IN", "EXPENSE"),
        ):
            with self.subTest(direction=direction, type=kind):
                with self.assertRaises(IntegrityError):
                    self.make_tx(direction=direction, type=kind)

    def test_reverses_is_set_exactly_for_a_reversal(self):
        original = self.make_tx()
        with self.assertRaises(IntegrityError):
            self.make_tx(reverses=original)  # not a REVERSAL
        with self.assertRaises(IntegrityError):
            self.make_tx(direction="OUT", type="REVERSAL")  # no original
        reversal = self.make_tx(direction="OUT", type="REVERSAL", reverses=original)
        self.assertEqual(original.reversal, reversal)

    def test_an_original_can_be_reversed_only_once(self):
        original = self.make_tx()
        self.make_tx(direction="OUT", type="REVERSAL", reverses=original)
        with self.assertRaises(IntegrityError):
            self.make_tx(direction="OUT", type="REVERSAL", reverses=original)

    def test_a_payment_amount_must_be_above_zero(self):
        money = self.make_tx()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Payment.objects.create(
                    sale_id=self.sale.pk, type="PAYMENT", financial_transaction=money,
                    amount=D("0"), method="BANK", received_by=self.staff,
                )

    def test_one_transaction_belongs_to_one_payment(self):
        payment = self.pay("10.00")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Payment.objects.create(
                    sale_id=self.sale.pk, type="PAYMENT",
                    financial_transaction=payment.financial_transaction,
                    amount=D("10"), method="BANK", received_by=self.staff,
                )

    def test_the_void_fields_go_together(self):
        payment = self.pay("10.00")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                # The protected manager refuses update(), so go below it.
                connection.cursor().execute(
                    "UPDATE finance_payment SET status = 'VOIDED' WHERE id = %s", [payment.pk]
                )

    def test_a_payment_can_be_voided_once_and_only_once(self):
        payment = self.pay("10.00")
        with transaction.atomic():
            payment.mark_voided(user=self.admin, reason="wrong amount")
        payment.refresh_from_db()
        self.assertEqual(payment.status, "VOIDED")
        with transaction.atomic():
            with self.assertRaises(Conflict):
                payment.mark_voided(user=self.admin, reason="again")


class LedgerTests(PaymentTestCase):
    def test_posted_rows_cannot_be_changed_or_deleted(self):
        payment = self.pay("10.00")
        money = payment.financial_transaction
        with self.assertRaises(ImmutableRowError):
            money.amount = D("99")
            money.save()
        with self.assertRaises(ImmutableRowError):
            money.delete()
        with self.assertRaises(ImmutableRowError):
            FinancialTransaction.objects.all().update(amount=D("1"))
        with self.assertRaises(ImmutableRowError):
            FinancialTransaction.objects.all().delete()
        with self.assertRaises(ImmutableRowError):
            payment.amount = D("99")
            payment.save()
        with self.assertRaises(ImmutableRowError):
            payment.delete()
        with self.assertRaises(ImmutableRowError):
            Payment.objects.all().update(amount=D("1"))
        money.refresh_from_db()
        self.assertEqual(money.amount, D("10.00"))

    def test_the_admin_site_shows_the_rows_and_changes_nothing(self):
        from django.contrib import admin

        for model in (FinancialTransaction, Payment):
            model_admin = admin.site._registry[model]
            self.assertFalse(model_admin.has_add_permission(None))
            self.assertFalse(model_admin.has_change_permission(None))
            self.assertFalse(model_admin.has_delete_permission(None))


class SelectorTests(PaymentTestCase):
    def tx(self, direction, amount, kind, account=None, **kwargs):
        with transaction.atomic():
            return FinancialTransaction.objects.create(
                account=account or self.cash, direction=direction, amount=D(amount),
                date=self.today, type=kind, created_by=self.admin, **kwargs,
            )

    def test_the_balance_is_opening_plus_in_minus_out(self):
        self.tx("IN", "100.00", "CUSTOMER_PAYMENT")
        self.tx("OUT", "30.25", "EXPENSE")
        self.assertEqual(selectors.account_current_balance(self.cash.pk), D("119.75"))
        self.assertEqual(selectors.account_current_balance(self.bank.pk), D("0.00"))

    def test_a_voided_entry_and_its_reversal_cancel_out(self):
        original = self.tx("OUT", "40.00", "EXPENSE")
        self.tx("IN", "40.00", "REVERSAL", reverses=original)
        self.assertEqual(selectors.account_current_balance(self.cash.pk), D("50.00"))
        self.assertTrue(selectors.account_has_transactions(self.cash.pk))

    def test_the_balance_of_a_missing_account_is_not_found(self):
        with self.assertRaises(NotFound):
            selectors.account_current_balance(999999)

    def test_sale_figures_count_posted_payments_only(self):
        self.pay("300.00")
        voided = self.pay("200.00")
        with transaction.atomic():
            voided.mark_voided(user=self.admin, reason="wrong amount")
        self.assertEqual(selectors.sale_amount_paid(self.sale.pk), D("300.00"))
        self.assertEqual(selectors.sale_amount_refunded(self.sale.pk), D("0.00"))
        # A refund row, written by hand: the refund service comes in step 15.
        money = self.tx("OUT", "50.00", "CUSTOMER_REFUND", account=self.bank)
        with transaction.atomic():
            Payment.objects.create(
                sale_id=self.sale.pk, type="REFUND", financial_transaction=money,
                amount=D("50.00"), method="BANK", received_by=self.admin,
            )
        self.assertEqual(selectors.sale_amount_paid(self.sale.pk), D("300.00"))
        self.assertEqual(selectors.sale_amount_refunded(self.sale.pk), D("50.00"))

    def test_the_sale_of_another_customer_is_not_mixed_in(self):
        other_customer = crm_services.create_customer(CustomerData(name="Musa"), self.admin)
        other = self.confirmed_sale(other_customer, self.product, self.batch, 1, "100.00")
        self.pay("10.00", sale=other)
        self.assertEqual(selectors.sale_amount_paid(self.sale.pk), D("0.00"))
        self.assertEqual(selectors.sale_amount_paid(other.pk), D("10.00"))


class RoleTests(PaymentTestCase):
    def held(self, role):
        from django.contrib.auth.models import Group

        return {
            f"{p.content_type.app_label}.{p.codename}"
            for p in Group.objects.get(name=role).permissions.all()
        }

    def test_who_may_record_payments(self):
        for role in (roles.ADMIN, roles.SALES_MANAGER, roles.SALES_STAFF):
            with self.subTest(role=role):
                self.assertIn("finance.add_payment", self.held(role))
        for role in (roles.ACCOUNTANT, roles.VIEWER, roles.FARM_MANAGER, roles.FARM_STAFF):
            with self.subTest(role=role):
                self.assertNotIn("finance.add_payment", self.held(role))

    def test_who_may_look_at_payments_and_transactions(self):
        for role in (roles.ADMIN, roles.ACCOUNTANT, roles.VIEWER):
            with self.subTest(role=role):
                self.assertTrue(
                    {"finance.view_payment", "finance.view_financialtransaction"} <= self.held(role)
                )
        for role in (roles.SALES_MANAGER, roles.SALES_STAFF):
            with self.subTest(role=role):
                self.assertIn("finance.view_payment", self.held(role))
                self.assertNotIn("finance.view_financialtransaction", self.held(role))
        for role in (roles.FARM_MANAGER, roles.FARM_STAFF):
            with self.subTest(role=role):
                self.assertFalse({p for p in self.held(role) if "payment" in p or "transaction" in p})

    def test_nobody_may_change_or_delete_the_ledger_through_a_permission(self):
        from django.contrib.auth.models import Group

        for group in Group.objects.all():
            held = self.held(group.name)
            for model in ("payment", "financialtransaction"):
                self.assertNotIn(f"finance.delete_{model}", held)
                self.assertNotIn(f"finance.change_{model}", held)
            self.assertNotIn("finance.add_financialtransaction", held)


class ConcurrencyTests(PaymentWorld, TransactionTestCase):
    """Real connections, as separate web requests would be (principle 7)."""

    def setUp(self):
        self.build_world()

    def run_threads(self, *jobs):
        results = [None] * len(jobs)
        barrier = threading.Barrier(len(jobs))

        def runner(index, job):
            try:
                barrier.wait(10)
                results[index] = ("ok", job())
            except Exception as error:  # noqa: BLE001 - the test inspects it
                results[index] = ("error", error)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=runner, args=(i, j)) for i, j in enumerate(jobs)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        return results

    def test_two_payments_cannot_both_take_the_last_of_what_is_owed(self):
        for round_ in range(5):
            sale = self.confirmed_sale(self.customer, self.product, self.batch, 1, "100.00")
            results = self.run_threads(
                lambda: self.pay("100.00", sale=sale),
                lambda: self.pay("100.00", sale=sale, account=self.cash),
            )
            kinds = sorted(kind for kind, _ in results)
            self.assertEqual(kinds, ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertIsInstance(error, Conflict)
            self.assertEqual(error.code, "overpayment")
            self.assertEqual(sales_selectors.amount_paid(sale.pk), D("100.00"))
            self.assertEqual(Payment.objects.filter(sale=sale).count(), 1)

    def test_the_same_request_key_sent_twice_at_once_posts_once(self):
        for round_ in range(5):
            sale = self.confirmed_sale(self.customer, self.product, self.batch, 1, "100.00")
            key = uuid.uuid4()
            results = self.run_threads(
                lambda: self.pay("100.00", sale=sale, request_key=key),
                lambda: self.pay("100.00", sale=sale, request_key=key),
            )
            self.assertEqual([kind for kind, _ in results], ["ok", "ok"], results)
            self.assertEqual(results[0][1].pk, results[1][1].pk)
            self.assertEqual(Payment.objects.filter(sale=sale).count(), 1)
            self.assertEqual(
                AuditLog.objects.filter(entity_type="PAYMENT", entity_id=results[0][1].pk).count(), 1
            )

    def test_a_payment_and_a_deactivation_never_leave_money_in_an_inactive_account(self):
        for round_ in range(6):
            account = services.create_financial_account(
                f"Race {round_}", "BANK", D("0"), self.accountant,
                opening_date=self.today - timedelta(days=10),
            )
            results = self.run_threads(
                lambda: self.pay("10.00", account=account),
                lambda: services.deactivate_financial_account(account.pk, self.accountant),
            )
            account.refresh_from_db()
            balance = selectors.account_current_balance(account.pk)
            if not account.is_active:
                self.assertEqual(balance, D("0.00"), results)
            outcomes = {kind for kind, _ in results}
            self.assertIn("ok", outcomes)
            for kind, value in results:
                if kind == "error":
                    self.assertIsInstance(value, Conflict)
                    self.assertIn(value.code, {"account_not_active", "account_balance_not_zero"})

    def test_a_payment_and_a_change_of_opening_balance_never_disagree(self):
        for round_ in range(6):
            account = services.create_financial_account(
                f"Open {round_}", "BANK", D("0"), self.accountant,
                opening_date=self.today - timedelta(days=10),
            )
            results = self.run_threads(
                lambda: self.pay("10.00", account=account),
                lambda: services.update_financial_account(
                    account.pk, {"opening_balance": D("500.00")}, self.accountant
                ),
            )
            paid = Payment.objects.filter(financial_transaction__account=account).count()
            account.refresh_from_db()
            if paid:
                # If the payment got in first, the opening figure is refused;
                # if the change got in first, the payment is on the new figure.
                self.assertEqual(
                    selectors.account_current_balance(account.pk),
                    account.opening_balance + D("10.00"),
                )
            update = results[1]
            if update[0] == "error":
                self.assertEqual(update[1].code, "account_has_transactions")
                self.assertEqual(account.opening_balance, D("0.00"))
            else:
                self.assertEqual(account.opening_balance, D("500.00"))

    def blocked_until_released(self, hold):
        """Hold a lock in this thread's transaction, start a payment, check it waits."""
        finished = threading.Event()
        outcome = []

        def pay_job():
            try:
                outcome.append(("ok", self.pay("10.00")))
            except Exception as error:  # noqa: BLE001
                outcome.append(("error", error))
            finally:
                finished.set()
                connections.close_all()

        thread = threading.Thread(target=pay_job)
        with transaction.atomic():
            hold()
            thread.start()
            waited = not finished.wait(1.0)
        thread.join(30)
        return waited, outcome

    def test_a_payment_waits_for_a_held_sale_lock(self):
        waited, outcome = self.blocked_until_released(
            lambda: sales_services.acquire_sale_lock(self.sale.pk)
        )
        self.assertTrue(waited)
        self.assertEqual(outcome[0][0], "ok")

    def test_a_payment_waits_for_a_held_account_lock(self):
        waited, outcome = self.blocked_until_released(
            lambda: services.acquire_account_lock([self.bank.pk])
        )
        self.assertTrue(waited)
        self.assertEqual(outcome[0][0], "ok")

    def test_a_payment_waits_while_the_lock_date_is_being_moved(self):
        waited, outcome = self.blocked_until_released(services._acquire_period_lock_exclusively)
        self.assertTrue(waited)
        self.assertEqual(outcome[0][0], "ok")

    def test_acquire_sale_lock_refuses_to_run_outside_a_transaction(self):
        with self.assertRaises(RuntimeError):
            sales_services.acquire_sale_lock(self.sale.pk)

    def test_acquire_sale_lock_returns_the_sale_and_refuses_a_missing_one(self):
        with transaction.atomic():
            info = sales_services.acquire_sale_lock(self.sale.pk)
            self.assertEqual(
                (info.id, info.customer_id, info.status, info.date),
                (self.sale.pk, self.customer.pk, "CONFIRMED", self.sale_date),
            )
            with self.assertRaises(NotFound):
                sales_services.acquire_sale_lock(999999)
