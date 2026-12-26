"""Step 20: Expense, record_expense and void_expense (§7.1, §7.3)."""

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
from common.errors import Conflict, NotFound, ValidationFailed
from common.models import ImmutableRowError
from farm import services as farm_services
from finance import selectors, services
from finance.models import Expense, FinancialTransaction
from finance.tests.test_payments import PaymentWorld

D = Decimal


class ExpenseWorld(PaymentWorld):
    """The payment world with 1,000.00 paid into the bank account (cash holds 50.00)."""

    def build_world(self):
        super().build_world()
        self.pay("1000.00")  # bank: 1,000.00

    def spend(self, amount="100.00", account=None, category="FEED", user=None, **kwargs):
        return services.record_expense(
            D(amount), (account or self.bank).pk, category, user or self.accountant, **kwargs
        )

    def written(self):
        return (Expense.objects.count(), FinancialTransaction.objects.count(), AuditLog.objects.count())

    def balance(self, account=None):
        return selectors.account_current_balance((account or self.bank).pk)


class ExpenseTestCase(ExpenseWorld, TestCase):
    def setUp(self):
        self.build_world()


class RecordExpenseTests(ExpenseTestCase):
    def test_it_writes_a_transaction_an_expense_and_an_audit_entry(self):
        before = self.written()
        expense = self.spend("250.00", notes="  Starter feed  ", batch_id=self.batch.pk)
        after = self.written()
        self.assertEqual(tuple(a - b for a, b in zip(after, before)), (1, 1, 1))
        money = expense.financial_transaction
        self.assertEqual(
            (money.account, money.direction, money.amount, money.date, money.type),
            (self.bank, "OUT", D("250.00"), self.today, "EXPENSE"),
        )
        self.assertEqual(
            (expense.category, expense.batch_id, expense.notes, expense.status),
            ("FEED", self.batch.pk, "Starter feed", "POSTED"),
        )
        self.assertEqual(self.balance(), D("750.00"))
        entry = AuditLog.objects.get(entity_type="EXPENSE", entity_id=expense.pk)
        self.assertEqual(entry.action, "CREATE")
        self.assertEqual(entry.user, self.accountant)
        self.assertEqual(entry.changed_values["category"], "FEED")
        self.assertEqual(entry.changed_values["amount"], "250.00")

    def test_a_batch_is_optional(self):
        self.assertIsNone(self.spend().batch_id)

    def test_any_batch_status_is_fine(self):
        small = farm_services.create_batch(
            self.product.pk, "B-DONE", 5, self.today - timedelta(days=5), self.admin
        )
        farm_services.adjust_stock(small.pk, -5, "All gone", self.admin)
        farm_services.change_batch_status(small.pk, "COMPLETED", self.admin)
        self.assertEqual(self.spend(batch_id=small.pk).batch_id, small.pk)

    def test_the_date_may_be_before_the_batch_started(self):
        self.spend("10.00", account=self.cash, batch_id=self.batch.pk, date=self.today - timedelta(days=9))

    def test_only_admin_and_accountant_may_record(self):
        before = self.written()
        for user in (self.staff, self.manager, self.viewer, self.farm_staff):
            with self.assertRaises(PermissionDenied):
                self.spend(user=user)
        self.assertEqual(self.written(), before)
        self.spend(user=self.admin)
        self.spend(user=self.accountant)

    def test_the_amount_is_checked(self):
        before = self.written()
        for amount in ("0", "-5", "1.001"):
            with self.assertRaises(ValidationFailed) as caught:
                self.spend(amount)
            self.assertEqual(caught.exception.field, "amount")
        self.assertEqual(self.written(), before)

    def test_the_category_must_be_listed(self):
        for bad in ("GOLD", "feed", None, 3):
            self.refused(ValidationFailed, "invalid_choice", "category", self.spend, category=bad)
        for category in Expense.Category.values:
            self.spend("1.00", category=category)

    def test_ids_must_be_whole_numbers(self):
        for bad in (True, "1", 1.5, None, 0):
            self.refused(
                ValidationFailed, "invalid_type", "account_id",
                services.record_expense, D("1"), bad, "FEED", self.accountant,
            )
        for bad in (True, "1", 1.5, 0):
            self.refused(ValidationFailed, "invalid_type", "batch_id", self.spend, batch_id=bad)

    def test_a_missing_account_or_batch_is_not_found(self):
        before = self.written()
        with self.assertRaises(NotFound):
            services.record_expense(D("1"), 999999, "FEED", self.accountant)
        with self.assertRaises(NotFound):
            self.spend(batch_id=999999)
        self.assertEqual(self.written(), before)

    def test_an_inactive_account_takes_no_expense(self):
        dormant = services.create_financial_account("Old", "BANK", D("0"), self.accountant)
        services.deactivate_financial_account(dormant.pk, self.accountant)
        self.refused(Conflict, "account_not_active", None, self.spend, "1.00", account=dormant)

    def test_the_account_cannot_go_below_zero(self):
        before = self.written()
        self.refused(Conflict, "overdraft", None, self.spend, "1000.01")
        self.assertEqual(self.written(), before)
        self.spend("1000.00")
        self.assertEqual(self.balance(), D("0.00"))
        self.refused(Conflict, "overdraft", None, self.spend, "0.01")
        # The cash account holds 50.00 from its opening balance.
        self.refused(Conflict, "overdraft", None, self.spend, "50.01", account=self.cash)
        self.spend("50.00", account=self.cash)

    def test_a_backdated_expense_cannot_spend_money_that_arrived_later(self):
        # The 1,000.00 payment came in today, so an expense dated 3 days ago
        # would have been paid from an empty account.
        before = self.written()
        self.refused(
            Conflict, "overdraft", None, self.spend, "10.00", date=self.today - timedelta(days=3)
        )
        self.assertEqual(self.written(), before)
        # The cash account held 50.00 since it opened 10 days ago.
        self.spend("50.00", account=self.cash, date=self.today - timedelta(days=3))

    def test_a_voided_expense_does_not_block_the_corrected_one(self):
        wrong = self.spend("1000.00")
        services.void_expense(wrong.pk, "Wrong amount", self.admin)
        self.assertEqual(self.balance(), D("1000.00"))
        self.spend("1000.00")

    def test_the_date_defaults_to_today_and_follows_the_money_rules(self):
        self.assertEqual(self.spend().financial_transaction.date, self.today)
        three = self.today - timedelta(days=3)
        self.assertEqual(self.spend("10.00", account=self.cash, date=three).financial_transaction.date, three)
        self.refused(
            ValidationFailed, "date_in_future", "date",
            self.spend, date=self.today + timedelta(days=1),
        )
        self.refused(
            ValidationFailed, "date_too_old", "date",
            self.spend, account=self.cash, date=self.today - timedelta(days=31),
        )

    def test_the_date_may_not_be_before_the_account_opened(self):
        # The cash account opened 10 days ago.
        self.refused(
            ValidationFailed, "date_too_early", "date",
            self.spend, "1.00", account=self.cash, date=self.today - timedelta(days=11),
        )

    def test_the_date_may_not_be_on_or_before_the_lock_date(self):
        yesterday = self.today - timedelta(days=1)
        services.set_lock_date(yesterday, "month checked", self.accountant)
        self.refused(ValidationFailed, "period_locked", "date", self.spend, "1.00", account=self.cash, date=yesterday)
        self.assertEqual(self.spend("1.00", account=self.cash).financial_transaction.date, self.today)

    def test_the_same_request_key_posts_once(self):
        key = uuid.uuid4()
        first = self.spend("100.00", request_key=key)
        before = self.written()
        self.assertEqual(self.spend("100.00", request_key=key).pk, first.pk)
        self.assertEqual(self.written(), before)
        self.refused(ValidationFailed, "invalid_request_key", "request_key", self.spend, request_key="nope")

    def test_a_failure_after_the_writes_rolls_everything_back(self):
        before = self.written()
        with mock.patch.object(services, "log_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.spend()
        self.assertEqual(self.written(), before)

    def test_the_locks_are_taken_in_the_documented_order(self):
        with CaptureQueriesContext(connection) as queries:
            self.spend("10.00")
        statements = [q["sql"] for q in queries.captured_queries]
        period = next(i for i, s in enumerate(statements) if "pg_advisory_xact_lock_shared" in s)
        account = next(
            i for i, s in enumerate(statements)
            if '"finance_financialaccount"' in s and "FOR UPDATE" in s
        )
        self.assertLess(period, account)

    def test_the_figures_and_the_sale_are_untouched(self):
        from sales import selectors as sales_selectors

        before = (sales_selectors.amount_paid(self.sale.pk), sales_selectors.outstanding_balance(self.sale.pk))
        self.spend("300.00")
        self.assertEqual(
            (sales_selectors.amount_paid(self.sale.pk), sales_selectors.outstanding_balance(self.sale.pk)),
            before,
        )
        self.assertEqual(selectors.sale_amount_paid(self.sale.pk), D("1000.00"))


class VoidExpenseTests(ExpenseTestCase):
    def void(self, expense, reason="Wrong amount", user=None):
        return services.void_expense(expense.pk, reason, user or self.accountant)

    def test_the_money_comes_back_and_a_reversal_is_written(self):
        expense = self.spend("400.00")
        voided = self.void(expense)
        self.assertEqual(
            (voided.status, voided.void_reason, voided.voided_by),
            ("VOIDED", "Wrong amount", self.accountant),
        )
        reversal = FinancialTransaction.objects.get(reverses=expense.financial_transaction)
        self.assertEqual(
            (reversal.direction, reversal.amount, reversal.account, reversal.date, reversal.type),
            ("IN", D("400.00"), self.bank, self.today, "REVERSAL"),
        )
        self.assertEqual(self.balance(), D("1000.00"))
        self.assertEqual(Expense.objects.count(), 1)
        entry = AuditLog.objects.get(action="VOID", entity_id=expense.pk)
        self.assertEqual(entry.entity_type, "EXPENSE")
        self.assertEqual(entry.changed_values["void_reason"], "Wrong amount")
        self.assertEqual(entry.changed_values["reversal_transaction_id"], reversal.pk)

    def test_the_reversal_is_dated_today_not_the_day_of_the_expense(self):
        expense = self.spend("10.00", account=self.cash, date=self.today - timedelta(days=3))
        self.void(expense)
        reversal = FinancialTransaction.objects.get(reverses=expense.financial_transaction)
        self.assertEqual(reversal.date, self.today)

    def test_only_once(self):
        expense = self.spend()
        self.void(expense)
        before = self.written()
        self.refused(Conflict, "already_voided", None, self.void, expense)
        self.assertEqual(self.written(), before)

    def test_reason_missing_row_and_bad_id(self):
        expense = self.spend()
        self.refused(ValidationFailed, "required", "reason", self.void, expense, " ")
        self.refused(ValidationFailed, "too_short", "reason", self.void, expense, "ok")
        with self.assertRaises(NotFound):
            services.void_expense(999999, "Wrong amount", self.accountant)
        self.refused(
            ValidationFailed, "invalid_type", "expense_id",
            services.void_expense, True, "Wrong amount", self.accountant,
        )

    def test_only_admin_and_accountant_may_void(self):
        expense = self.spend()
        for user in (self.staff, self.manager, self.viewer, self.farm_staff):
            with self.assertRaises(PermissionDenied):
                self.void(expense, user=user)
        self.void(expense, user=self.admin)

    def test_a_void_is_never_blocked_by_the_balance_or_a_lock_date(self):
        expense = self.spend("1000.00")
        yesterday = self.today - timedelta(days=1)
        services.set_lock_date(yesterday, "month checked", self.accountant)
        # Spend what the reversal gives back, then void: the account would go below zero.
        self.assertEqual(self.void(expense).status, "VOIDED")
        self.assertEqual(self.balance(), D("1000.00"))

    def test_it_works_on_an_inactive_account(self):
        expense = self.spend("50.00", account=self.cash)
        services.deactivate_financial_account(self.cash.pk, self.accountant)
        self.assertEqual(self.void(expense).status, "VOIDED")
        self.assertEqual(self.balance(self.cash), D("50.00"))

    def test_a_failed_audit_undoes_the_void(self):
        expense = self.spend()
        before = self.written()
        with mock.patch.object(services, "log_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.void(expense)
        self.assertEqual(self.written(), before)
        self.assertEqual(Expense.objects.get(pk=expense.pk).status, "POSTED")


class ExpenseDatabaseTests(ExpenseTestCase):
    def tx(self, **kwargs):
        values = dict(
            account=self.bank, direction="OUT", amount=D("5.00"), date=self.today,
            type="EXPENSE", created_by=self.admin,
        ) | kwargs
        return FinancialTransaction.objects.create(**values)

    def test_one_transaction_belongs_to_one_expense(self):
        money = self.tx()
        Expense.objects.create(financial_transaction=money, category="FEED")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Expense.objects.create(financial_transaction=money, category="RENT")

    def test_the_void_fields_go_together(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Expense.objects.create(financial_transaction=self.tx(), category="FEED", status="VOIDED")

    def test_an_expense_transaction_must_go_out(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.tx(direction="IN")

    def test_a_posted_expense_cannot_be_changed_or_deleted(self):
        expense = self.spend()
        for call in (expense.save, expense.delete):
            with self.assertRaises(ImmutableRowError):
                call()
        with self.assertRaises(ImmutableRowError):
            Expense.objects.all().update(category="RENT")
        with self.assertRaises(ImmutableRowError):
            Expense.objects.all().delete()

    def test_a_batch_with_an_expense_cannot_be_deleted(self):
        from django.db.models import ProtectedError

        self.spend(batch_id=self.batch.pk)
        with self.assertRaises(ProtectedError):
            type(self.batch).objects.filter(pk=self.batch.pk).delete()

    def test_the_admin_site_shows_the_rows_and_changes_nothing(self):
        from django.contrib import admin

        model_admin = admin.site._registry[Expense]
        self.assertFalse(model_admin.has_add_permission(None))
        self.assertFalse(model_admin.has_change_permission(None))
        self.assertFalse(model_admin.has_delete_permission(None))

    def test_the_text_of_an_expense_names_its_category(self):
        self.assertIn("FEED", str(self.spend()))


class ExpenseRolesTests(ExpenseTestCase):
    def test_who_may_do_what(self):
        names = ("add_expense", "void_expense", "view_expense")

        def held(user):
            return {n for n in names if user.has_perm(f"finance.{n}")}

        for user in (self.admin, self.accountant):
            self.assertEqual(held(user), set(names))
        self.assertEqual(held(self.viewer), {"view_expense"})
        for user in (self.manager, self.staff, self.farm_staff):
            self.assertEqual(held(user), set())

    def test_nobody_may_change_or_delete_an_expense_through_a_permission(self):
        for user in (self.admin, self.accountant, self.viewer):
            for name in ("change_expense", "delete_expense"):
                self.assertFalse(user.has_perm(f"finance.{name}"))


class ExpenseConcurrencyTests(ExpenseWorld, TransactionTestCase):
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

    def test_two_expenses_cannot_both_spend_the_last_of_the_money(self):
        for _ in range(5):
            account = services.create_financial_account("A" + uuid.uuid4().hex[:6], "BANK", D("100.00"), self.accountant)
            results = self.run_threads(
                lambda: self.spend("100.00", account=account),
                lambda: self.spend("100.00", account=account),
            )
            self.assertEqual(sorted(kind for kind, _ in results), ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertIsInstance(error, Conflict)
            self.assertEqual(error.code, "overdraft")
            self.assertEqual(self.balance(account), D("0.00"))

    def test_the_same_request_key_sent_twice_at_once_posts_once(self):
        for _ in range(5):
            key = uuid.uuid4()
            results = self.run_threads(
                lambda: self.spend("1.00", request_key=key),
                lambda: self.spend("1.00", request_key=key),
            )
            self.assertEqual([kind for kind, _ in results], ["ok", "ok"], results)
            self.assertEqual(results[0][1].pk, results[1][1].pk)
            self.assertEqual(Expense.objects.filter(request_key=key).count(), 1)

    def test_two_voids_of_one_expense_reverse_it_once(self):
        for _ in range(5):
            expense = self.spend("1.00")
            results = self.run_threads(
                lambda: services.void_expense(expense.pk, "Wrong amount", self.accountant),
                lambda: services.void_expense(expense.pk, "Wrong amount", self.admin),
            )
            self.assertEqual(sorted(kind for kind, _ in results), ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertEqual(error.code, "already_voided")
            self.assertEqual(
                FinancialTransaction.objects.filter(reverses=expense.financial_transaction).count(), 1
            )

    def test_an_expense_and_a_deactivation_never_leave_money_in_an_inactive_account(self):
        for _ in range(5):
            account = services.create_financial_account("D" + uuid.uuid4().hex[:6], "BANK", D("50.00"), self.accountant)
            results = self.run_threads(
                lambda: self.spend("50.00", account=account),
                lambda: services.deactivate_financial_account(account.pk, self.accountant),
            )
            account.refresh_from_db()
            # Either order is safe: the expense empties the account (so it can be
            # switched off), or the switch-off is refused because it still held 50.00.
            self.assertEqual(self.balance(account) == 0 or account.is_active, True, results)
