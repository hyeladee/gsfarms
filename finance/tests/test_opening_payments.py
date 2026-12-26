"""Step 19: record_opening_balance_payment and voiding it (§7.1, §7.3)."""

import threading
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext

from audit.models import AuditLog
from crm import services as crm_services
from crm.shapes import CustomerData
from common.errors import Conflict, NotFound, ValidationFailed
from finance import selectors, services
from finance.models import FinancialTransaction, Payment
from finance.tests.test_payments import PaymentWorld
from sales import selectors as sales_selectors
from sales import services as sales_services
from sales.models import CustomerOpeningBalance

D = Decimal


class OpeningWorld(PaymentWorld):
    """The payment world, plus a 1,000.00 opening balance for the customer."""

    def build_world(self):
        super().build_world()
        self.owed = sales_services.record_opening_balance(
            self.customer.pk, D("1000.00"), "Excel balance", self.manager
        )

    def pay_owed(self, amount="100.00", account=None, method=None, user=None, balance=None, **kwargs):
        account = account or self.bank
        return services.record_opening_balance_payment(
            (balance or self.owed).pk,
            D(amount),
            account.pk,
            method or account.type,
            user or self.staff,
            **kwargs,
        )


class OpeningPaymentTestCase(OpeningWorld, TestCase):
    def setUp(self):
        self.build_world()


class RecordOpeningPaymentTests(OpeningPaymentTestCase):
    def test_it_writes_a_transaction_a_payment_and_an_audit_entry(self):
        before = self.counts()
        payment = self.pay_owed("250.00")
        after = self.counts()
        self.assertEqual(tuple(a - b for a, b in zip(after, before)), (1, 1, 1))
        money = payment.financial_transaction
        self.assertEqual(
            (money.account, money.direction, money.amount, money.date, money.type),
            (self.bank, "IN", D("250.00"), self.today, "CUSTOMER_PAYMENT"),
        )
        self.assertEqual(money.reference, f"Opening balance {self.owed.pk}")
        self.assertEqual(
            (payment.opening_balance, payment.sale, payment.type, payment.amount,
             payment.method, payment.received_by, payment.status),
            (self.owed, None, "PAYMENT", D("250.00"), "BANK", self.staff, "POSTED"),
        )
        entry = AuditLog.objects.get(entity_type="PAYMENT", entity_id=payment.pk)
        self.assertEqual(entry.action, "CREATE")
        self.assertEqual(entry.changed_values["opening_balance_id"], self.owed.pk)
        self.assertNotIn("sale_id", entry.changed_values)

    def test_the_figures_follow_the_payments_and_no_sale_is_touched(self):
        sale_before = (sales_selectors.amount_paid(self.sale.pk), sales_selectors.outstanding_balance(self.sale.pk))
        self.pay_owed("400.00")
        self.pay_owed("100.00", account=self.cash)
        self.assertEqual(sales_selectors.opening_balance_paid(self.owed.pk), D("500.00"))
        self.assertEqual(sales_selectors.opening_balance_outstanding(self.owed.pk), D("500.00"))
        self.assertEqual(selectors.account_current_balance(self.bank.pk), D("400.00"))
        self.assertEqual(
            (sales_selectors.amount_paid(self.sale.pk), sales_selectors.outstanding_balance(self.sale.pk)),
            sale_before,
        )

    def test_staff_manager_and_admin_may_record_but_others_may_not(self):
        for user in (self.staff, self.manager, self.admin):
            self.pay_owed("1.00", user=user)
        before = self.counts()
        for user in (self.accountant, self.viewer, self.farm_staff):
            with self.assertRaises(PermissionDenied):
                self.pay_owed("1.00", user=user)
        self.assertEqual(self.counts(), before)

    def test_the_amount_is_checked(self):
        for amount in ("0", "-5", "1.001"):
            with self.assertRaises(ValidationFailed) as caught:
                self.pay_owed(amount)
            self.assertEqual(caught.exception.field, "amount")

    def test_a_payment_cannot_be_more_than_is_owed(self):
        before = self.counts()
        self.refused(Conflict, "overpayment", None, self.pay_owed, "1000.01")
        self.pay_owed("1000.00")
        self.refused(Conflict, "overpayment", None, self.pay_owed, "0.01")
        self.assertEqual(self.counts()[0], before[0] + 1)

    def test_a_voided_balance_takes_no_payment(self):
        sales_services.void_opening_balance(self.owed.pk, "Wrong amount", self.manager)
        before = self.counts()
        self.refused(Conflict, "opening_balance_not_posted", None, self.pay_owed)
        self.assertEqual(self.counts(), before)

    def test_a_missing_balance_or_account_is_not_found(self):
        with self.assertRaises(NotFound):
            services.record_opening_balance_payment(999999, D("1"), self.bank.pk, "BANK", self.staff)
        with self.assertRaises(NotFound):
            services.record_opening_balance_payment(self.owed.pk, D("1"), 999999, "BANK", self.staff)

    def test_ids_must_be_whole_numbers(self):
        for bad in (True, "1", 1.5, None, 0):
            self.refused(
                ValidationFailed, "invalid_type", "opening_balance_id",
                services.record_opening_balance_payment, bad, D("1"), self.bank.pk, "BANK", self.staff,
            )
            self.refused(
                ValidationFailed, "invalid_type", "account_id",
                services.record_opening_balance_payment, self.owed.pk, D("1"), bad, "BANK", self.staff,
            )

    def test_an_inactive_account_takes_no_payment(self):
        dormant = services.create_financial_account("Old", "BANK", D("0"), self.accountant)
        services.deactivate_financial_account(dormant.pk, self.accountant)
        self.refused(Conflict, "account_not_active", None, self.pay_owed, "1.00", account=dormant)

    def test_the_method_must_be_the_type_of_the_account(self):
        self.refused(ValidationFailed, "method_mismatch", "method", self.pay_owed, "1.00", method="CASH")
        self.refused(ValidationFailed, "invalid_choice", "method", self.pay_owed, "1.00", method="GOLD")

    def test_the_date_defaults_to_today_and_may_go_back_but_not_before_the_balance(self):
        self.assertEqual(self.pay_owed("1.00").financial_transaction.date, self.today)
        # The balance is dated today, so no earlier day is allowed.
        yesterday = self.today - timedelta(days=1)
        self.refused(ValidationFailed, "date_too_early", "date", self.pay_owed, "1.00", date=yesterday)
        self.refused(
            ValidationFailed, "date_in_future", "date",
            self.pay_owed, "1.00", date=self.today + timedelta(days=1),
        )

    def test_the_date_may_not_be_before_the_account_opened(self):
        late = services.create_financial_account(
            "Late", "BANK", D("0"), self.accountant, opening_date=self.today
        )
        self.refused(ValidationFailed, "date_too_early", "date",
                     self.pay_owed, "1.00", account=late, date=self.today - timedelta(days=1))

    def test_the_date_may_not_be_on_or_before_the_lock_date(self):
        # The balance is dated today, and the lock date is always before today,
        # so make the balance older by hand (it is as if it were recorded days ago).
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE sales_customeropeningbalance SET date = %s WHERE id = %s",
                [self.today - timedelta(days=5), self.owed.pk],
            )
        yesterday = self.today - timedelta(days=1)
        services.set_lock_date(yesterday, "month checked", self.accountant)
        self.refused(ValidationFailed, "period_locked", "date", self.pay_owed, "10.00", date=yesterday)
        self.refused(
            ValidationFailed, "period_locked", "date", self.pay_owed, "10.00",
            date=yesterday - timedelta(days=1),
        )
        self.assertEqual(self.pay_owed("10.00", date=self.today).financial_transaction.date, self.today)

    def test_the_same_request_key_posts_once(self):
        key = uuid.uuid4()
        first = self.pay_owed("100.00", request_key=key)
        before = self.counts()
        self.assertEqual(self.pay_owed("100.00", request_key=key).pk, first.pk)
        self.assertEqual(self.counts(), before)

    def test_a_replay_returns_the_payment_even_when_it_would_now_be_refused(self):
        key = uuid.uuid4()
        first = self.pay_owed("1000.00", request_key=key)
        self.assertEqual(self.pay_owed("1000.00", request_key=key).pk, first.pk)

    def test_a_failure_after_the_writes_rolls_everything_back(self):
        before = self.counts()
        with mock.patch.object(services, "log_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.pay_owed()
        self.assertEqual(self.counts(), before)

    def test_the_locks_are_taken_in_the_documented_order(self):
        # §2.1, principle 7: period lock, then the opening balance row, then
        # the account.
        with CaptureQueriesContext(connection) as queries:
            self.pay_owed("10.00")
        statements = [q["sql"] for q in queries.captured_queries]

        def index(test):
            return next(i for i, sql in enumerate(statements) if test(sql))

        period = index(lambda sql: "pg_advisory_xact_lock_shared" in sql)
        balance = index(
            lambda sql: '"sales_customeropeningbalance"' in sql and "FOR UPDATE" in sql
        )
        account = index(
            lambda sql: '"finance_financialaccount"' in sql and "FOR UPDATE" in sql
        )
        self.assertLess(period, balance)
        self.assertLess(balance, account)

    def test_it_never_counts_as_a_sale_payment(self):
        self.pay_owed("10.00")
        self.assertEqual(selectors.sale_amount_paid(self.sale.pk), D("0.00"))
        self.assertEqual(Payment.objects.filter(sale=self.sale).count(), 0)


class VoidOpeningPaymentTests(OpeningPaymentTestCase):
    def void(self, payment, reason="Wrong customer", user=None):
        return services.void_payment(payment.pk, reason, user or self.admin)

    def test_the_debt_comes_back_and_a_reversal_is_written(self):
        payment = self.pay_owed("400.00")
        voided = self.void(payment)
        self.assertEqual((voided.status, voided.void_reason, voided.voided_by), ("VOIDED", "Wrong customer", self.admin))
        reversal = FinancialTransaction.objects.get(reverses=payment.financial_transaction)
        self.assertEqual(
            (reversal.direction, reversal.amount, reversal.account, reversal.date, reversal.type),
            ("OUT", D("400.00"), self.bank, self.today, "REVERSAL"),
        )
        self.assertEqual(sales_selectors.opening_balance_outstanding(self.owed.pk), D("1000.00"))
        self.assertEqual(selectors.account_current_balance(self.bank.pk), D("0.00"))
        self.assertTrue(AuditLog.objects.filter(action="VOID", entity_id=payment.pk).exists())

    def test_only_once(self):
        payment = self.pay_owed()
        self.void(payment)
        self.refused(Conflict, "already_voided", None, self.void, payment)

    def test_a_void_is_never_blocked_by_the_account_balance(self):
        payment = self.pay_owed("400.00")
        # Take the money out, so the reversal would leave the account below 0.
        services.create_financial_account("Other", "BANK", D("0"), self.accountant)
        FinancialTransaction.objects.create(
            account=self.bank, direction="OUT", amount=D("400.00"), date=self.today,
            type="EXPENSE", created_by=self.admin,
        )
        self.assertEqual(self.void(payment).status, "VOIDED")

    def test_it_works_on_an_inactive_account(self):
        payment = self.pay_owed("400.00", account=self.cash)
        FinancialTransaction.objects.create(
            account=self.cash, direction="OUT", amount=D("450.00"), date=self.today,
            type="EXPENSE", created_by=self.admin,
        )
        self.assertEqual(self.void(payment).status, "VOIDED")

    def test_a_balance_with_other_payments_keeps_them(self):
        keep = self.pay_owed("100.00")
        gone = self.pay_owed("200.00")
        self.void(gone)
        self.assertEqual(sales_selectors.opening_balance_paid(self.owed.pk), D("100.00"))
        self.assertEqual(Payment.objects.get(pk=keep.pk).status, "POSTED")

    def test_who_may_void(self):
        payment = self.pay_owed()
        for user in (self.staff, self.manager, self.viewer, self.farm_staff):
            with self.assertRaises(PermissionDenied):
                self.void(payment, user=user)
        self.void(payment, user=self.accountant)

    def test_a_payment_on_a_voided_balance_cannot_be_voided(self):
        # Not reachable through the services (the balance cannot be voided while
        # a payment is POSTED), so make the state by hand.
        payment = self.pay_owed()
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE sales_customeropeningbalance SET status = 'VOIDED', "
                "voided_by_id = %s, voided_at = now(), void_reason = 'by hand' WHERE id = %s",
                [self.admin.pk, self.owed.pk],
            )
        self.refused(Conflict, "opening_balance_not_posted", None, self.void, payment)

    def test_a_sale_payment_still_follows_the_sale_rules(self):
        on_sale = self.pay("100.00")
        self.refund = services.record_refund(
            self.sale.pk, D("100.00"), self.bank.pk, "BANK", self.accountant
        )
        self.refused(Conflict, "void_exceeds_net_paid", None, self.void, on_sale)
        self.assertEqual(self.void(self.refund).status, "VOIDED")
        self.assertEqual(self.void(on_sale).status, "VOIDED")


class OpeningPaymentDatabaseTests(OpeningPaymentTestCase):
    def money(self):
        return FinancialTransaction.objects.create(
            account=self.bank, direction="IN", amount=D("5.00"), date=self.today,
            type="CUSTOMER_PAYMENT", created_by=self.admin,
        )

    def make(self, **kwargs):
        values = {
            "financial_transaction": None, "type": "PAYMENT", "amount": D("5.00"),
            "method": "BANK", "received_by": self.admin,
        } | kwargs
        with transaction.atomic():
            values["financial_transaction"] = self.money()
            return Payment.objects.create(**values)

    def test_exactly_one_of_sale_and_opening_balance(self):
        self.make(sale=self.sale)
        self.make(opening_balance=self.owed)
        for bad in ({}, {"sale": self.sale, "opening_balance": self.owed}):
            with self.assertRaises(IntegrityError):
                self.make(**bad)

    def test_a_refund_cannot_be_on_an_opening_balance(self):
        with self.assertRaises(IntegrityError):
            self.make(opening_balance=self.owed, type="REFUND")

    def test_a_refund_on_a_sale_is_still_fine(self):
        self.make(sale=self.sale, type="REFUND")

    def test_the_text_of_a_payment_names_its_target(self):
        self.assertIn("opening balance", str(self.pay_owed()))
        self.assertIn("sale", str(self.pay()))


class OpeningPaymentConcurrencyTests(OpeningWorld, TransactionTestCase):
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

    def fresh_balance(self, amount="100.00"):
        customer = crm_services.create_customer(
            CustomerData(name=f"C{uuid.uuid4().hex[:6]}"), self.admin
        )
        return sales_services.record_opening_balance(customer.pk, D(amount), "Excel", self.manager)

    def test_two_payments_cannot_both_take_the_last_of_what_is_owed(self):
        for _ in range(5):
            balance = self.fresh_balance()
            results = self.run_threads(
                lambda: self.pay_owed("100.00", balance=balance),
                lambda: self.pay_owed("100.00", balance=balance, account=self.cash),
            )
            self.assertEqual(sorted(kind for kind, _ in results), ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertIsInstance(error, Conflict)
            self.assertEqual(error.code, "overpayment")
            self.assertEqual(sales_selectors.opening_balance_paid(balance.pk), D("100.00"))

    def test_the_same_request_key_sent_twice_at_once_posts_once(self):
        for _ in range(5):
            balance = self.fresh_balance()
            key = uuid.uuid4()
            results = self.run_threads(
                lambda: self.pay_owed("100.00", balance=balance, request_key=key),
                lambda: self.pay_owed("100.00", balance=balance, request_key=key),
            )
            self.assertEqual([kind for kind, _ in results], ["ok", "ok"], results)
            self.assertEqual(results[0][1].pk, results[1][1].pk)
            self.assertEqual(Payment.objects.filter(opening_balance=balance).count(), 1)

    def test_a_payment_and_a_void_of_the_balance_never_leave_money_on_a_voided_debt(self):
        for _ in range(5):
            balance = self.fresh_balance()
            results = self.run_threads(
                lambda: self.pay_owed("100.00", balance=balance),
                lambda: sales_services.void_opening_balance(balance.pk, "Wrong amount", self.manager),
            )
            balance.refresh_from_db()
            posted = Payment.objects.filter(opening_balance=balance, status="POSTED").count()
            if balance.status == "VOIDED":
                self.assertEqual(posted, 0, results)
            else:
                self.assertEqual(posted, 1, results)
            self.assertEqual(sum(1 for kind, _ in results if kind == "ok"), 1, results)

    def test_a_payment_waits_for_a_held_opening_balance_lock(self):
        finished = threading.Event()
        outcome = []

        def pay_job():
            try:
                outcome.append(("ok", self.pay_owed("10.00")))
            except Exception as error:  # noqa: BLE001
                outcome.append(("error", error))
            finally:
                finished.set()
                connections.close_all()

        thread = threading.Thread(target=pay_job)
        with transaction.atomic():
            sales_services.acquire_opening_balance_lock(self.owed.pk)
            thread.start()
            waited = not finished.wait(1.0)
        thread.join(30)
        self.assertTrue(waited)
        self.assertEqual(outcome[0][0], "ok")

    def test_acquire_opening_balance_lock_needs_a_transaction_and_a_real_row(self):
        with self.assertRaises(RuntimeError):
            sales_services.acquire_opening_balance_lock(self.owed.pk)
        with transaction.atomic():
            info = sales_services.acquire_opening_balance_lock(self.owed.pk)
            self.assertEqual(
                (info.id, info.customer_id, info.status, info.date),
                (self.owed.pk, self.customer.pk, "POSTED", self.today),
            )
            with self.assertRaises(NotFound):
                sales_services.acquire_opening_balance_lock(999999)
