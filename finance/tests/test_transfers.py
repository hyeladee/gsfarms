"""Step 21: Transfer, execute_transfer and void_transfer (§7.1, §7.3)."""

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
from finance import selectors, services
from finance.models import Expense, FinancialTransaction, Payment, Transfer
from finance.tests.test_expenses import ExpenseWorld

D = Decimal


class TransferWorld(ExpenseWorld):
    """bank holds 1,000.00 (paid in today); cash holds 50.00 (opened 10 days ago)."""

    def move(self, amount="100.00", source=None, dest=None, user=None, **kwargs):
        return services.execute_transfer(
            (source or self.bank).pk,
            (dest or self.cash).pk,
            D(amount),
            user or self.accountant,
            **kwargs,
        )

    def written(self):
        return (
            Transfer.objects.count(),
            FinancialTransaction.objects.count(),
            AuditLog.objects.count(),
        )


class TransferTestCase(TransferWorld, TestCase):
    def setUp(self):
        self.build_world()


class ExecuteTransferTests(TransferTestCase):
    def test_it_writes_two_legs_a_transfer_and_an_audit_entry(self):
        before = self.written()
        transfer = self.move("250.00", notes="  Float for the shop  ")
        after = self.written()
        self.assertEqual(tuple(a - b for a, b in zip(after, before)), (1, 2, 1))
        out_leg, in_leg = transfer.source_transaction, transfer.destination_transaction
        self.assertEqual(
            (out_leg.account, out_leg.direction, out_leg.amount, out_leg.date, out_leg.type),
            (self.bank, "OUT", D("250.00"), self.today, "TRANSFER"),
        )
        self.assertEqual(
            (in_leg.account, in_leg.direction, in_leg.amount, in_leg.date, in_leg.type),
            (self.cash, "IN", D("250.00"), self.today, "TRANSFER"),
        )
        self.assertEqual(out_leg.description, "Float for the shop")
        self.assertEqual(in_leg.description, "Float for the shop")
        self.assertEqual(out_leg.reference, f"Transfer to account {self.cash.pk}")
        self.assertEqual(in_leg.reference, f"Transfer from account {self.bank.pk}")
        self.assertEqual((transfer.notes, transfer.status), ("Float for the shop", "POSTED"))
        self.assertEqual(self.balance(self.bank), D("750.00"))
        self.assertEqual(self.balance(self.cash), D("300.00"))
        entry = AuditLog.objects.get(entity_type="TRANSFER", entity_id=transfer.pk)
        self.assertEqual((entry.action, entry.user), ("CREATE", self.accountant))
        self.assertEqual(entry.changed_values["amount"], "250.00")
        self.assertEqual(entry.changed_values["source_account_id"], self.bank.pk)
        self.assertEqual(entry.changed_values["dest_account_id"], self.cash.pk)
        self.assertEqual(entry.changed_values["source_transaction_id"], out_leg.pk)
        self.assertEqual(entry.changed_values["destination_transaction_id"], in_leg.pk)
        self.assertEqual(entry.changed_values["date"], self.today.isoformat())

    def test_it_is_never_revenue_or_expense(self):
        expenses, payments = Expense.objects.count(), Payment.objects.count()
        self.move("100.00")
        self.assertEqual((Expense.objects.count(), Payment.objects.count()), (expenses, payments))
        self.assertEqual(
            set(FinancialTransaction.objects.filter(reference__startswith="Transfer").values_list("type", flat=True)),
            {"TRANSFER"},
        )
        self.assertEqual(selectors.sale_amount_paid(self.sale.pk), D("1000.00"))

    def test_only_admin_and_accountant_may_move_money(self):
        before = self.written()
        for user in (self.staff, self.manager, self.viewer, self.farm_staff):
            with self.assertRaises(PermissionDenied):
                self.move(user=user)
        self.assertEqual(self.written(), before)
        self.move("1.00", user=self.admin)
        self.move("1.00", user=self.accountant)

    def test_the_amount_is_checked(self):
        before = self.written()
        for amount in ("0", "-5", "1.001"):
            with self.assertRaises(ValidationFailed) as caught:
                self.move(amount)
            self.assertEqual(caught.exception.field, "amount")
        self.assertEqual(self.written(), before)

    def test_a_transfer_to_the_same_account_is_refused(self):
        self.refused(ValidationFailed, "same_account", "dest_account_id", self.move, source=self.bank, dest=self.bank)

    def test_ids_must_be_whole_numbers(self):
        for bad in (True, "1", 1.5, None, 0):
            self.refused(
                ValidationFailed, "invalid_type", "source_account_id",
                services.execute_transfer, bad, self.cash.pk, D("1"), self.accountant,
            )
            self.refused(
                ValidationFailed, "invalid_type", "dest_account_id",
                services.execute_transfer, self.bank.pk, bad, D("1"), self.accountant,
            )

    def test_a_missing_account_is_not_found(self):
        before = self.written()
        with self.assertRaises(NotFound):
            services.execute_transfer(999999, self.cash.pk, D("1"), self.accountant)
        with self.assertRaises(NotFound):
            services.execute_transfer(self.bank.pk, 999999, D("1"), self.accountant)
        self.assertEqual(self.written(), before)

    def test_both_accounts_must_be_active(self):
        dormant = services.create_financial_account("Old", "BANK", D("0"), self.accountant)
        services.deactivate_financial_account(dormant.pk, self.accountant)
        self.refused(Conflict, "account_not_active", None, self.move, "1.00", dest=dormant)
        self.refused(Conflict, "account_not_active", None, self.move, "1.00", source=dormant, dest=self.bank)

    def test_the_source_cannot_go_below_zero(self):
        before = self.written()
        self.refused(Conflict, "overdraft", None, self.move, "1000.01")
        self.assertEqual(self.written(), before)
        self.move("1000.00")
        self.assertEqual(self.balance(self.bank), D("0.00"))
        self.refused(Conflict, "overdraft", None, self.move, "0.01")

    def test_the_destination_balance_never_matters(self):
        self.move("1000.00")
        self.assertEqual(self.balance(self.cash), D("1050.00"))

    def test_a_backdated_transfer_cannot_spend_money_that_arrived_later(self):
        # The 1,000.00 came into the bank today; three days ago it held nothing.
        three = self.today - timedelta(days=3)
        self.refused(Conflict, "overdraft", None, self.move, "10.00", date=three)
        done = self.move("50.00", source=self.cash, dest=self.bank, date=three)
        self.assertEqual(done.source_transaction.date, three)
        self.refused(Conflict, "overdraft", None, self.move, "0.01", source=self.cash, dest=self.bank, date=three)

    def test_a_voided_transfer_does_not_block_the_corrected_one(self):
        wrong = self.move("1000.00")
        services.void_transfer(wrong.pk, "Wrong account", self.admin)
        self.assertEqual(self.balance(self.bank), D("1000.00"))
        self.move("1000.00")

    def test_the_date_defaults_to_today_and_follows_the_money_rules(self):
        self.assertEqual(self.move("1.00").source_transaction.date, self.today)
        self.refused(ValidationFailed, "date_in_future", "date", self.move, date=self.today + timedelta(days=1))
        self.refused(
            ValidationFailed, "date_too_old", "date",
            self.move, "1.00", source=self.cash, dest=self.bank, date=self.today - timedelta(days=31),
        )

    def test_the_date_may_not_be_before_either_account_opened(self):
        fresh = services.create_financial_account("Fresh", "BANK", D("0"), self.accountant)  # opened today
        three = self.today - timedelta(days=3)
        # The destination opened today, the source ten days ago.
        self.refused(ValidationFailed, "date_too_early", "date", self.move, "1.00", source=self.cash, dest=fresh, date=three)
        # And the other way round: the source opened today.
        self.refused(ValidationFailed, "date_too_early", "date", self.move, "1.00", source=fresh, dest=self.cash, date=three)

    def test_the_date_may_not_be_on_or_before_the_lock_date(self):
        yesterday = self.today - timedelta(days=1)
        services.set_lock_date(yesterday, "month checked", self.accountant)
        self.refused(ValidationFailed, "period_locked", "date", self.move, "1.00", date=yesterday)
        self.assertEqual(self.move("1.00").source_transaction.date, self.today)

    def test_the_same_request_key_posts_once(self):
        key = uuid.uuid4()
        first = self.move("100.00", request_key=key)
        before = self.written()
        self.assertEqual(self.move("100.00", request_key=key).pk, first.pk)
        self.assertEqual(self.written(), before)
        self.refused(ValidationFailed, "invalid_request_key", "request_key", self.move, request_key="nope")

    def test_a_failure_after_the_writes_rolls_everything_back(self):
        before = self.written()
        with mock.patch.object(services, "log_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.move()
        self.assertEqual(self.written(), before)

    def test_the_locks_are_taken_in_the_documented_order(self):
        # Period lock first, then both accounts in one statement, in ascending id.
        with CaptureQueriesContext(connection) as queries:
            self.move("10.00")
        statements = [q["sql"] for q in queries.captured_queries]
        period = next(i for i, s in enumerate(statements) if "pg_advisory_xact_lock_shared" in s)
        locks = [
            i for i, s in enumerate(statements)
            if '"finance_financialaccount"' in s and "FOR UPDATE" in s
        ]
        self.assertEqual(len(locks), 1)
        self.assertLess(period, locks[0])
        self.assertIn('ORDER BY "finance_financialaccount"."id"', statements[locks[0]])


class VoidTransferTests(TransferTestCase):
    def void(self, transfer, reason="Wrong account", user=None):
        return services.void_transfer(transfer.pk, reason, user or self.accountant)

    def test_both_balances_come_back_and_two_reversals_are_written(self):
        transfer = self.move("400.00")
        voided = self.void(transfer)
        self.assertEqual(
            (voided.status, voided.void_reason, voided.voided_by),
            ("VOIDED", "Wrong account", self.accountant),
        )
        back = FinancialTransaction.objects.get(reverses=transfer.source_transaction)
        out = FinancialTransaction.objects.get(reverses=transfer.destination_transaction)
        self.assertEqual(
            (back.account, back.direction, back.amount, back.date, back.type),
            (self.bank, "IN", D("400.00"), self.today, "REVERSAL"),
        )
        self.assertEqual(
            (out.account, out.direction, out.amount, out.date, out.type),
            (self.cash, "OUT", D("400.00"), self.today, "REVERSAL"),
        )
        self.assertEqual(self.balance(self.bank), D("1000.00"))
        self.assertEqual(self.balance(self.cash), D("50.00"))
        self.assertEqual(Transfer.objects.count(), 1)
        entry = AuditLog.objects.get(action="VOID", entity_id=transfer.pk)
        self.assertEqual(entry.entity_type, "TRANSFER")
        self.assertEqual(entry.changed_values["void_reason"], "Wrong account")
        self.assertEqual(sorted(entry.changed_values["reversal_transaction_ids"]), sorted([back.pk, out.pk]))

    def test_the_reversals_are_dated_today_not_the_day_of_the_transfer(self):
        three = self.today - timedelta(days=3)
        transfer = self.move("10.00", source=self.cash, dest=self.bank, date=three)
        self.void(transfer)
        for leg in (transfer.source_transaction, transfer.destination_transaction):
            self.assertEqual(FinancialTransaction.objects.get(reverses=leg).date, self.today)

    def test_only_once(self):
        transfer = self.move()
        self.void(transfer)
        before = self.written()
        self.refused(Conflict, "already_voided", None, self.void, transfer)
        self.assertEqual(self.written(), before)

    def test_reason_missing_row_and_bad_id(self):
        transfer = self.move()
        self.refused(ValidationFailed, "required", "reason", self.void, transfer, " ")
        self.refused(ValidationFailed, "too_short", "reason", self.void, transfer, "ok")
        with self.assertRaises(NotFound):
            services.void_transfer(999999, "Wrong account", self.accountant)
        self.refused(
            ValidationFailed, "invalid_type", "transfer_id",
            services.void_transfer, True, "Wrong account", self.accountant,
        )

    def test_only_admin_and_accountant_may_void(self):
        transfer = self.move()
        for user in (self.staff, self.manager, self.viewer, self.farm_staff):
            with self.assertRaises(PermissionDenied):
                self.void(transfer, user=user)
        self.void(transfer, user=self.admin)

    def test_a_void_is_never_blocked_by_a_balance_or_a_lock_date(self):
        transfer = self.move("1000.00")
        self.spend("1000.00", account=self.cash)  # the destination spends what arrived
        services.set_lock_date(self.today - timedelta(days=1), "month checked", self.accountant)
        self.assertEqual(self.void(transfer).status, "VOIDED")
        # The destination is now below zero: allowed for a void (§2.4.7).
        self.assertLess(self.balance(self.cash), D("0.00"))

    def test_it_works_on_inactive_accounts(self):
        transfer = self.move("50.00", source=self.cash, dest=self.bank)
        # cash now holds 0, so it can be switched off.
        services.deactivate_financial_account(self.cash.pk, self.accountant)
        self.assertEqual(self.void(transfer).status, "VOIDED")
        self.assertEqual(self.balance(self.cash), D("50.00"))

    def test_a_failed_audit_undoes_the_void(self):
        transfer = self.move()
        before = self.written()
        with mock.patch.object(services, "log_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.void(transfer)
        self.assertEqual(self.written(), before)
        self.assertEqual(Transfer.objects.get(pk=transfer.pk).status, "POSTED")

    def test_a_failure_on_the_second_reversal_undoes_the_first(self):
        transfer = self.move()
        before = self.written()
        real_create = FinancialTransaction.objects.create
        calls = []

        def flaky(**kwargs):
            calls.append(kwargs)
            if len(calls) == 2:
                raise RuntimeError("second leg failed")
            return real_create(**kwargs)

        with mock.patch.object(FinancialTransaction.objects, "create", side_effect=flaky):
            with self.assertRaises(RuntimeError):
                self.void(transfer)
        self.assertEqual(self.written(), before)
        self.assertEqual(Transfer.objects.get(pk=transfer.pk).status, "POSTED")


class TransferDatabaseTests(TransferTestCase):
    def leg(self, **kwargs):
        values = dict(
            account=self.bank, direction="OUT", amount=D("5.00"), date=self.today,
            type="TRANSFER", created_by=self.admin,
        ) | kwargs
        return FinancialTransaction.objects.create(**values)

    def test_the_two_legs_must_differ(self):
        leg = self.leg()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Transfer.objects.create(source_transaction=leg, destination_transaction=leg)

    def test_a_leg_belongs_to_one_transfer(self):
        out_leg, in_leg, other = self.leg(), self.leg(direction="IN"), self.leg(direction="IN")
        Transfer.objects.create(source_transaction=out_leg, destination_transaction=in_leg)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Transfer.objects.create(source_transaction=out_leg, destination_transaction=other)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Transfer.objects.create(source_transaction=self.leg(), destination_transaction=in_leg)

    def test_the_void_fields_go_together(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Transfer.objects.create(
                source_transaction=self.leg(), destination_transaction=self.leg(direction="IN"),
                status="VOIDED",
            )

    def test_a_posted_transfer_cannot_be_changed_or_deleted(self):
        transfer = self.move()
        for call in (transfer.save, transfer.delete):
            with self.assertRaises(ImmutableRowError):
                call()
        with self.assertRaises(ImmutableRowError):
            Transfer.objects.all().update(notes="x")
        with self.assertRaises(ImmutableRowError):
            Transfer.objects.all().delete()

    def test_the_admin_site_shows_the_rows_and_changes_nothing(self):
        from django.contrib import admin

        model_admin = admin.site._registry[Transfer]
        self.assertFalse(model_admin.has_add_permission(None))
        self.assertFalse(model_admin.has_change_permission(None))
        self.assertFalse(model_admin.has_delete_permission(None))

    def test_the_text_of_a_transfer_names_it(self):
        transfer = self.move()
        self.assertIn(str(transfer.pk), str(transfer))


class TransferRolesTests(TransferTestCase):
    def test_who_may_do_what(self):
        names = ("execute_transfer", "void_transfer", "view_transfer")

        def held(user):
            return {n for n in names if user.has_perm(f"finance.{n}")}

        for user in (self.admin, self.accountant):
            self.assertEqual(held(user), set(names))
        self.assertEqual(held(self.viewer), {"view_transfer"})
        for user in (self.manager, self.staff, self.farm_staff):
            self.assertEqual(held(user), set())
        for user in (self.admin, self.accountant, self.viewer):
            for name in ("add_transfer", "change_transfer", "delete_transfer"):
                self.assertFalse(user.has_perm(f"finance.{name}"))


class TransferConcurrencyTests(TransferWorld, TransactionTestCase):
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

    def account(self, opening="100.00"):
        return services.create_financial_account(
            "A" + uuid.uuid4().hex[:8], "BANK", D(opening), self.accountant
        )

    def test_two_transfers_cannot_both_drain_the_same_source(self):
        for _ in range(5):
            source, dest = self.account("100.00"), self.account("0.00")
            results = self.run_threads(
                lambda: self.move("100.00", source=source, dest=dest),
                lambda: self.move("100.00", source=source, dest=dest),
            )
            self.assertEqual(sorted(kind for kind, _ in results), ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertIsInstance(error, Conflict)
            self.assertEqual(error.code, "overdraft")
            self.assertEqual(self.balance(source), D("0.00"))
            self.assertEqual(self.balance(dest), D("100.00"))

    def test_opposite_transfers_at_once_do_not_deadlock(self):
        for _ in range(8):
            first, second = self.account("100.00"), self.account("100.00")
            results = self.run_threads(
                lambda: self.move("10.00", source=first, dest=second),
                lambda: self.move("10.00", source=second, dest=first),
            )
            self.assertEqual([kind for kind, _ in results], ["ok", "ok"], results)
            self.assertEqual(self.balance(first), D("100.00"))
            self.assertEqual(self.balance(second), D("100.00"))

    def test_the_same_request_key_sent_twice_at_once_posts_once(self):
        for _ in range(5):
            source, dest = self.account("100.00"), self.account("0.00")
            key = uuid.uuid4()
            results = self.run_threads(
                lambda: self.move("10.00", source=source, dest=dest, request_key=key),
                lambda: self.move("10.00", source=source, dest=dest, request_key=key),
            )
            self.assertEqual([kind for kind, _ in results], ["ok", "ok"], results)
            self.assertEqual(results[0][1].pk, results[1][1].pk)
            self.assertEqual(Transfer.objects.filter(request_key=key).count(), 1)

    def test_two_voids_of_one_transfer_reverse_it_once(self):
        for _ in range(5):
            source, dest = self.account("100.00"), self.account("0.00")
            transfer = self.move("10.00", source=source, dest=dest)
            results = self.run_threads(
                lambda: services.void_transfer(transfer.pk, "Wrong account", self.accountant),
                lambda: services.void_transfer(transfer.pk, "Wrong account", self.admin),
            )
            self.assertEqual(sorted(kind for kind, _ in results), ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertEqual(error.code, "already_voided")
            self.assertEqual(
                FinancialTransaction.objects.filter(
                    reverses__in=[transfer.source_transaction, transfer.destination_transaction]
                ).count(),
                2,
            )
            self.assertEqual(self.balance(source), D("100.00"))
            self.assertEqual(self.balance(dest), D("0.00"))
