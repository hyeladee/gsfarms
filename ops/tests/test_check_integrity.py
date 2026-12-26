"""
Step 24: the integrity check (architecture doc §2.4.4 and §2.4.8).

A clean world must report nothing. Then each fact is broken on purpose, with
raw SQL (the ledgers refuse every change through the ORM, which is the point),
and the check must name it.
"""

import datetime
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction

from audit.models import AuditLog
from audit.services import CREATE, log_event
from crm import selectors as crm_selectors
from farm import selectors as farm_selectors
from farm import services as farm_services
from finance import selectors as finance_selectors
from finance import services as finance_services
from finance.models import FinancialTransaction
from sales import selectors as sales_selectors
from sales.models import CustomerOpeningBalance, SaleItem
from sales.tests.test_figures import SalesFigureTestCase
from users import selectors as users_selectors
from users.models import User

D = Decimal

SELECTORS = {
    "farm": farm_selectors,
    "sales": sales_selectors,
    "finance": finance_selectors,
    "crm": crm_selectors,
    "users": users_selectors,
}


class IntegrityWorld(SalesFigureTestCase):
    """
    The rich sales world, plus quarantine with a release and a death inside it,
    a voided mortality, a voided transfer, a lock date, and an audit entry for
    every test user (the setup command will write the first Admin's).
    """

    def setUp(self):
        self.build_world()
        self.other_batch = farm_services.create_batch(
            self.product.pk, "Other", 50, self.today - datetime.timedelta(days=5), self.admin
        )
        self.incident = farm_services.quarantine_stock(
            self.batch.pk, 20, "sick birds", self.admin
        )
        farm_services.release_quarantine(self.incident.pk, 5, self.admin)
        self.died = farm_services.record_mortality(
            self.batch.pk, 3, None, self.admin, from_quarantine_id=self.incident.pk
        )
        self.voided_death = farm_services.record_mortality(
            self.batch.pk, 2, None, self.admin
        )
        farm_services.void_mortality(self.voided_death.pk, "typed twice", self.admin)
        self.expense = finance_services.record_expense(
            D("20.00"), self.bank.pk, "FEED", self.accountant
        )
        self.voided_expense = finance_services.record_expense(
            D("15.00"), self.bank.pk, "FEED", self.accountant
        )
        finance_services.void_expense(self.voided_expense.pk, "typed twice", self.accountant)
        finance_services.execute_transfer(
            self.cash.pk, self.bank.pk, D("10.00"), self.accountant
        )
        transfer = finance_services.execute_transfer(
            self.bank.pk, self.cash.pk, D("5.00"), self.accountant
        )
        self.voided_transfer = transfer
        finance_services.void_transfer(transfer.pk, "wrong account", self.accountant)
        finance_services.set_lock_date(
            self.today - datetime.timedelta(days=30), "month closed", self.accountant
        )
        with transaction.atomic():
            for user in User.objects.all():
                log_event(self.admin, CREATE, user)
        self.item_a_id = SaleItem.objects.get(sale=self.a).pk
        self.item_f_id = SaleItem.objects.get(sale=self.f).pk
        self.item_e_id = SaleItem.objects.get(sale=self.e).pk

    # --- helpers -----------------------------------------------------------

    def run_sql(self, sql, *params):
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.rowcount

    def settle(self):
        """Flush deferred checks so DDL can run inside the test transaction."""
        self.run_sql("SET CONSTRAINTS ALL IMMEDIATE")

    def damage(self, sql, *params):
        """Run one statement and require that it really changed something."""
        self.assertGreater(self.run_sql(sql, *params), 0, sql)

    def problems(self):
        found = []
        for name, module in SELECTORS.items():
            found += [(name, p) for p in module.integrity_problems()]
        return found

    def codes(self):
        return {p.check for _, p in self.problems()}

    def assertFound(self, code, mention=None):
        found = [p for _, p in self.problems() if p.check == code]
        self.assertTrue(found, f"{code} not reported; got {sorted(self.codes())}")
        if mention is not None:
            self.assertTrue(
                any(str(mention) in p.detail for p in found),
                f"{code} does not mention {mention}: {[p.detail for p in found]}",
            )


class CleanWorldTests(IntegrityWorld):
    def test_a_clean_world_reports_nothing(self):
        self.assertEqual(self.problems(), [])

    def test_the_command_passes_on_a_clean_world(self):
        out = StringIO()
        call_command("check_integrity", stdout=out)
        self.assertIn("No problems found. 0 problem(s), 0 warning(s).", out.getvalue())

    def test_a_user_made_without_an_audit_entry_is_reported(self):
        self.damage(
            "DELETE FROM audit_auditlog WHERE entity_type='USER' AND entity_id=%s",
            self.viewer.pk,
        )
        self.assertFound("audit.missing_create", self.viewer.pk)


class FarmFactsTests(IntegrityWorld):
    def test_negative_live_and_available_stock(self):
        self.damage(
            "UPDATE farm_birdmovement SET quantity=-5000 WHERE id="
            "(SELECT min(id) FROM farm_birdmovement WHERE type='SALE')"
        )
        self.assertFound("stock.live_negative")
        self.assertFound("stock.available_negative")

    def test_more_quarantined_than_live(self):
        self.damage(
            "UPDATE farm_quarantineevent SET quantity=quantity+100000 "
            "WHERE type='RELEASE' AND batch_id=%s",
            self.batch.pk,
        )
        self.assertFound("stock.quarantined_negative")
        self.assertFound("stock.available_above_live")
        self.assertFound("quarantine.remaining_negative", self.incident.pk)

    def test_the_initial_movement_differs(self):
        self.damage(
            "UPDATE farm_birdmovement SET quantity=quantity+1 "
            "WHERE type='INITIAL' AND batch_id=%s",
            self.other_batch.pk,
        )
        self.assertFound("stock.initial_mismatch", self.other_batch.pk)

    def test_the_initial_movement_is_missing(self):
        self.damage(
            "DELETE FROM farm_birdmovement WHERE type='INITIAL' AND batch_id=%s",
            self.other_batch.pk,
        )
        self.assertFound("stock.initial_missing", self.other_batch.pk)

    def test_two_initial_movements(self):
        self.settle()
        self.run_sql("DROP INDEX IF EXISTS farm_birdmovement_one_initial_per_batch")
        self.run_sql(
            "ALTER TABLE farm_birdmovement DROP CONSTRAINT IF EXISTS "
            "farm_birdmovement_one_per_type_and_reference"
        )
        self.damage(
            "INSERT INTO farm_birdmovement (batch_id, quantity, type, reference_id, date, "
            "notes, created_at, created_by_id, request_key) "
            "SELECT batch_id, quantity, type, reference_id, date, notes, created_at, "
            "created_by_id, NULL FROM farm_birdmovement WHERE type='INITIAL' AND batch_id=%s",
            self.other_batch.pk,
        )
        self.assertFound("stock.initial_repeated", self.other_batch.pk)

    def test_a_release_on_another_batch(self):
        self.damage(
            "UPDATE farm_quarantineevent SET batch_id=%s WHERE type='RELEASE'",
            self.other_batch.pk,
        )
        self.assertFound("quarantine.batch_mismatch")

    def test_a_death_whose_mortality_was_voided(self):
        self.damage(
            "UPDATE farm_mortalityrecord SET status='VOIDED', voided_by_id=%s, "
            "voided_at=now(), void_reason='x' WHERE id=%s",
            self.admin.pk,
            self.died.pk,
        )
        self.assertFound("quarantine.died_without_mortality")

    def test_a_death_whose_quantity_differs_from_its_mortality(self):
        self.damage(
            "UPDATE farm_quarantineevent SET quantity=quantity+1 WHERE type='DIED'"
        )
        self.assertFound("quarantine.died_without_mortality")

    def test_a_death_whose_mortality_is_on_another_batch(self):
        self.damage(
            "UPDATE farm_mortalityrecord SET batch_id=%s WHERE id=%s",
            self.other_batch.pk,
            self.died.pk,
        )
        self.assertFound("quarantine.died_without_mortality")

    def test_future_dates(self):
        for table in ("farm_birdmovement", "farm_quarantineevent", "farm_mortalityrecord"):
            with self.subTest(table):
                self.damage(
                    f"UPDATE {table} SET date=CURRENT_DATE + 5 WHERE id="
                    f"(SELECT max(id) FROM {table})"
                )
                self.assertFound("dates.future")
                self.damage(f"UPDATE {table} SET date=CURRENT_DATE - 1 WHERE date > CURRENT_DATE")
                self.assertNotIn("dates.future", self.codes())

    def test_missing_audit_entries(self):
        for entity, row_id, action, code in (
            ("BATCH", self.batch.pk, "CREATE", "audit.missing_create"),
            ("PRODUCT", self.product.pk, "CREATE", "audit.missing_create"),
            ("MORTALITY", self.died.pk, "CREATE", "audit.missing_create"),
            ("MORTALITY", self.voided_death.pk, "VOID", "audit.missing_void"),
        ):
            with self.subTest(entity, action=action):
                self.damage(
                    "DELETE FROM audit_auditlog WHERE entity_type=%s AND entity_id=%s "
                    "AND action=%s",
                    entity,
                    row_id,
                    action,
                )
                self.assertFound(code, row_id)

    def test_a_movement_and_a_quarantine_event_without_audit(self):
        self.damage(
            "DELETE FROM audit_auditlog WHERE entity_type IN "
            "('BIRD_MOVEMENT', 'QUARANTINE_EVENT') AND entity_id=%s",
            self.incident.pk,
        )
        self.assertFound("audit.missing_create")


class SalesFactsTests(IntegrityWorld):
    def test_a_confirmed_sale_without_its_movement(self):
        self.damage(
            "DELETE FROM farm_birdmovement WHERE type='SALE' AND reference_id=%s",
            self.item_a_id,
        )
        self.assertFound("sales_stock.confirmed_movements", self.a.pk)

    def test_a_cancelled_sale_without_its_reversal(self):
        self.damage(
            "DELETE FROM farm_birdmovement WHERE type='SALE_REVERSAL' AND reference_id=%s",
            self.item_e_id,
        )
        self.assertFound("sales_stock.cancelled_movements", self.e.pk)

    def test_a_draft_sale_with_a_movement(self):
        self.damage(
            "UPDATE farm_birdmovement SET reference_id=%s WHERE type='SALE' AND reference_id=%s",
            self.item_f_id,
            self.item_a_id,
        )
        self.assertFound("sales_stock.draft_has_movements", self.f.pk)

    def test_discount_above_the_subtotal(self):
        self.damage("UPDATE sales_sale SET discount=5000 WHERE id=%s", self.a.pk)
        self.assertFound("sales.discount_exceeds_subtotal", self.a.pk)

    def test_a_confirmed_sale_worth_nothing(self):
        self.damage("UPDATE sales_sale SET discount=1000 WHERE id=%s", self.a.pk)
        self.assertFound("sales.total_not_positive", self.a.pk)
        self.assertNotIn("sales.discount_exceeds_subtotal", self.codes())

    def test_a_confirmed_sale_without_a_confirmation_time(self):
        self.settle()
        self.run_sql("ALTER TABLE sales_sale DROP CONSTRAINT sales_sale_confirmed_has_date")
        self.damage("UPDATE sales_sale SET confirmed_at=NULL WHERE id=%s", self.a.pk)
        self.assertFound("sales.confirmed_without_date", self.a.pk)

    def test_a_cancelled_sale_that_still_has_money_and_returns(self):
        self.damage(
            "UPDATE sales_sale SET status='CANCELLED', cancelled_at=now(), "
            "cancelled_by_id=%s, cancel_reason='x' WHERE id=%s",
            self.admin.pk,
            self.a.pk,
        )
        self.assertFound("sales.cancelled_has_money", self.a.pk)
        self.assertFound("sales.cancelled_has_returns_or_adjustments", self.a.pk)

    def test_a_cancelled_sale_that_still_has_an_adjustment(self):
        self.damage(
            "UPDATE sales_sale SET status='CANCELLED', cancelled_at=now(), "
            "cancelled_by_id=%s, cancel_reason='x' WHERE id=%s",
            self.admin.pk,
            self.h.pk,
        )
        self.assertFound("sales.cancelled_has_returns_or_adjustments", self.h.pk)
        self.assertNotIn("sales.cancelled_has_money", [p.check for _, p in self.problems()
                                                      if str(self.h.pk) in p.detail])

    def test_more_returned_than_sold(self):
        self.damage(
            "UPDATE sales_salereturnitem SET quantity=99 WHERE sale_item_id=%s",
            self.item_a_id,
        )
        self.assertFound("returns.more_than_sold")

    def test_a_refund_larger_than_what_was_paid(self):
        self.damage(
            "UPDATE finance_financialtransaction SET amount=5000 WHERE id="
            "(SELECT financial_transaction_id FROM finance_payment "
            "WHERE sale_id=%s AND type='REFUND')",
            self.a.pk,
        )
        self.damage(
            "UPDATE finance_payment SET amount=5000 WHERE sale_id=%s AND type='REFUND'",
            self.a.pk,
        )
        self.assertFound("money.refund_exceeds_paid", self.a.pk)

    def test_a_negative_balance_on_a_sale(self):
        self.damage(
            "UPDATE sales_saleadjustment SET amount=amount+100000 WHERE sale_id=%s "
            "AND status='POSTED'",
            self.b.pk,
        )
        self.assertFound("money.balance_negative", self.b.pk)

    def test_a_payment_moved_to_a_draft_sale(self):
        self.damage(
            "UPDATE finance_payment SET sale_id=%s WHERE id="
            "(SELECT min(id) FROM finance_payment WHERE sale_id=%s AND type='PAYMENT')",
            self.f.pk,
            self.d.pk,
        )
        self.assertFound("dates.payment_before_target")
        self.assertFound("money.refund_exceeds_paid", self.d.pk)

    def test_a_draft_sale_with_money_on_it(self):
        self.damage("UPDATE sales_sale SET status='DRAFT' WHERE id=%s", self.c.pk)
        self.damage(
            "UPDATE sales_sale SET status='DRAFT' WHERE id=%s", self.d.pk
        )
        self.assertFound("money.draft_has_money", self.d.pk)

    def test_an_opening_balance_paid_more_than_its_amount(self):
        self.damage(
            "UPDATE sales_customeropeningbalance SET amount=100 WHERE id=%s", self.owed.pk
        )
        self.assertFound("money.opening_overpaid", self.owed.pk)

    def test_a_voided_opening_balance_with_a_payment(self):
        self.damage(
            "UPDATE sales_customeropeningbalance SET status='VOIDED', voided_by_id=%s, "
            "voided_at=now(), void_reason='x' WHERE id=%s",
            self.admin.pk,
            self.owed.pk,
        )
        self.assertFound("money.opening_voided_with_payment", self.owed.pk)

    def test_two_posted_opening_balances_for_one_customer(self):
        self.settle()
        self.run_sql("DROP INDEX IF EXISTS sales_customeropeningbalance_one_posted")
        self.run_sql(
            "ALTER TABLE sales_customeropeningbalance DROP CONSTRAINT IF EXISTS "
            "sales_customeropeningbalance_one_posted_per_customer"
        )
        CustomerOpeningBalance.objects.create(
            customer=self.lender,
            amount=D("5.00"),
            date=self.today,
            notes="second",
            created_by=self.manager,
        )
        self.assertFound("money.opening_several_posted", self.lender.pk)

    def test_a_payment_dated_before_its_sale(self):
        self.damage(
            "UPDATE finance_financialtransaction SET date=CURRENT_DATE - 5 WHERE id="
            "(SELECT financial_transaction_id FROM finance_payment "
            "WHERE sale_id=%s AND type='PAYMENT' LIMIT 1)",
            self.b.pk,
        )
        self.assertFound("dates.payment_before_target")

    def test_future_dates(self):
        for table in ("sales_sale", "sales_salereturn", "sales_saleadjustment",
                      "sales_customeropeningbalance"):
            with self.subTest(table):
                self.damage(
                    f"UPDATE {table} SET date=CURRENT_DATE + 5 WHERE id="
                    f"(SELECT max(id) FROM {table} WHERE date IS NOT NULL)"
                )
                self.assertFound("dates.future")
                self.damage(f"UPDATE {table} SET date=CURRENT_DATE - 1 WHERE date > CURRENT_DATE")
                self.assertNotIn("dates.future", self.codes())

    def test_missing_audit_entries(self):
        void_return = self.b.returns.get().pk
        for entity, row_id, action, code in (
            ("SALE", self.a.pk, "CREATE", "audit.missing_create"),
            ("SALE_ITEM", self.item_a_id, "CREATE", "audit.missing_create"),
            ("SALE_RETURN", void_return, "CREATE", "audit.missing_create"),
            ("OPENING_BALANCE", self.owed.pk, "CREATE", "audit.missing_create"),
            ("OPENING_BALANCE", self.voided_balance.pk, "VOID", "audit.missing_void"),
            ("SALE_ADJUSTMENT", self.b.adjustments.filter(status="VOIDED").get().pk,
             "VOID", "audit.missing_void"),
        ):
            with self.subTest(entity, action=action):
                self.damage(
                    "DELETE FROM audit_auditlog WHERE entity_type=%s AND entity_id=%s "
                    "AND action=%s",
                    entity,
                    row_id,
                    action,
                )
                self.assertFound(code, row_id)


class FinanceFactsTests(IntegrityWorld):
    def payment_of(self, sale, kind="PAYMENT"):
        return sale.payments.filter(type=kind, status="POSTED").first()

    def test_a_payment_that_differs_from_its_transaction(self):
        payment = self.payment_of(self.a)
        self.damage("UPDATE finance_payment SET amount=amount+1 WHERE id=%s", payment.pk)
        self.assertFound("money.payment_amount_differs", payment.pk)

    def test_a_payment_whose_transaction_runs_the_wrong_way(self):
        payment = self.payment_of(self.a)
        self.damage("UPDATE finance_payment SET type='REFUND' WHERE id=%s", payment.pk)
        self.assertFound("money.payment_direction", payment.pk)

    def test_a_voided_payment_without_a_reversal(self):
        voided = self.owed.payments.filter(status="VOIDED").get()
        self.damage(
            "DELETE FROM finance_financialtransaction WHERE type='REVERSAL' AND reverses_id=%s",
            voided.financial_transaction_id,
        )
        self.assertFound("reversals.missing", f"payment {voided.pk}")

    def test_a_voided_transfer_with_only_one_reversal(self):
        self.damage(
            "DELETE FROM finance_financialtransaction WHERE type='REVERSAL' AND reverses_id=%s",
            self.voided_transfer.source_transaction_id,
        )
        self.assertFound("reversals.missing", f"transfer {self.voided_transfer.pk}")

    def test_a_voided_expense_without_a_reversal(self):
        expense = self.voided_expense
        self.damage(
            "DELETE FROM finance_financialtransaction WHERE type='REVERSAL' AND reverses_id=%s",
            expense.financial_transaction_id,
        )
        self.assertFound("reversals.missing", f"expense {expense.pk}")

    def test_a_reversal_that_differs_from_its_original(self):
        voided = self.owed.payments.filter(status="VOIDED").get()
        reversal = FinancialTransaction.objects.get(reverses_id=voided.financial_transaction_id)
        self.damage(
            "UPDATE finance_financialtransaction SET amount=amount+1 WHERE id=%s", reversal.pk
        )
        self.assertFound("reversals.mismatch", reversal.pk)

    def test_a_reversal_in_the_wrong_account(self):
        voided = self.owed.payments.filter(status="VOIDED").get()
        reversal = FinancialTransaction.objects.get(reverses_id=voided.financial_transaction_id)
        self.damage(
            "UPDATE finance_financialtransaction SET account_id=%s WHERE id=%s",
            self.cash.pk,
            reversal.pk,
        )
        self.assertFound("reversals.mismatch", reversal.pk)

    def test_a_reversal_that_no_voided_record_accounts_for(self):
        voided = self.owed.payments.filter(status="VOIDED").get()
        self.damage(
            "UPDATE finance_payment SET status='POSTED', voided_by_id=NULL, voided_at=NULL, "
            "void_reason=NULL WHERE id=%s",
            voided.pk,
        )
        self.assertFound("reversals.unused")

    def test_a_transaction_dated_before_its_account_opened(self):
        txn = self.payment_of(self.a).financial_transaction_id
        self.damage(
            "UPDATE finance_financialtransaction t SET date=a.opening_date - 1 "
            "FROM finance_financialaccount a WHERE a.id=t.account_id AND t.id=%s",
            txn,
        )
        self.assertFound("dates.before_account_opening", txn)

    def test_a_transaction_dated_after_today(self):
        txn = self.payment_of(self.a).financial_transaction_id
        self.damage(
            "UPDATE finance_financialtransaction SET date=CURRENT_DATE + 5 WHERE id=%s", txn
        )
        self.assertFound("dates.future", txn)

    def test_a_balance_below_zero_is_only_a_warning(self):
        self.damage(
            "UPDATE finance_financialtransaction SET amount=999999 WHERE id=%s",
            self.expense.financial_transaction_id,
        )
        found = [p for p in finance_selectors.integrity_problems() if p.check == "balance.negative"]
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].warning)
        self.assertEqual([p for p in finance_selectors.integrity_problems() if not p.warning], [])

    def test_missing_audit_entries(self):
        payment = self.payment_of(self.a)
        voided = self.owed.payments.filter(status="VOIDED").get()
        from finance.models import PeriodLock

        for entity, row_id, action, code in (
            ("FINANCIAL_ACCOUNT", self.bank.pk, "CREATE", "audit.missing_create"),
            ("PAYMENT", payment.pk, "CREATE", "audit.missing_create"),
            ("PAYMENT", voided.pk, "VOID", "audit.missing_void"),
            ("EXPENSE", self.expense.pk, "CREATE", "audit.missing_create"),
            ("EXPENSE", self.voided_expense.pk, "VOID", "audit.missing_void"),
            ("TRANSFER", self.voided_transfer.pk, "CREATE", "audit.missing_create"),
            ("TRANSFER", self.voided_transfer.pk, "VOID", "audit.missing_void"),
            ("PERIOD_LOCK", PeriodLock.objects.get().pk, "CREATE", "audit.missing_create"),
        ):
            with self.subTest(entity, action=action):
                self.damage(
                    "DELETE FROM audit_auditlog WHERE entity_type=%s AND entity_id=%s "
                    "AND action=%s",
                    entity,
                    row_id,
                    action,
                )
                self.assertFound(code, row_id)


class UsersAndCustomersTests(IntegrityWorld):
    def test_no_active_admin(self):
        self.damage("UPDATE users_user SET is_active=false WHERE id=%s", self.admin.pk)
        self.assertFound("users.no_active_admin")

    def test_a_customer_without_an_audit_entry(self):
        self.damage(
            "DELETE FROM audit_auditlog WHERE entity_type='CUSTOMER' AND entity_id=%s",
            self.customer.pk,
        )
        self.assertFound("audit.missing_create", self.customer.pk)

    def test_an_unknown_audit_kind_is_an_error(self):
        from audit.selectors import audit_actions

        with self.assertRaises(ValueError):
            audit_actions("BATCHES")


class CommandTests(IntegrityWorld):
    def run_command(self):
        out = StringIO()
        try:
            call_command("check_integrity", stdout=out)
        except CommandError as error:
            return out.getvalue(), str(error)
        return out.getvalue(), None

    def test_a_problem_is_printed_and_fails_the_command(self):
        self.damage("UPDATE sales_sale SET discount=5000 WHERE id=%s", self.a.pk)
        output, error = self.run_command()
        self.assertIn("PROBLEM [sales] sales.discount_exceeds_subtotal", output)
        self.assertIn(str(self.a.pk), output)
        self.assertIsNotNone(error)
        self.assertIn("problem(s)", error)

    def test_every_problem_is_printed_not_just_the_first(self):
        self.damage("UPDATE sales_sale SET discount=5000 WHERE id=%s", self.a.pk)
        self.damage("UPDATE users_user SET is_active=false WHERE id=%s", self.admin.pk)
        output, error = self.run_command()
        self.assertIn("[sales] sales.discount_exceeds_subtotal", output)
        self.assertIn("[users] users.no_active_admin", output)
        self.assertIsNotNone(error)

    def test_a_warning_alone_does_not_fail_the_command(self):
        self.damage(
            "UPDATE finance_financialtransaction SET amount=999999 WHERE id=%s",
            self.expense.financial_transaction_id,
        )
        output, error = self.run_command()
        self.assertIsNone(error)
        self.assertIn("WARNING [finance] balance.negative", output)
        self.assertIn("0 problem(s), 1 warning(s).", output)

    def test_the_command_changes_nothing(self):
        self.damage("UPDATE sales_sale SET discount=5000 WHERE id=%s", self.a.pk)

        def snapshot():
            counts = {}
            with connection.cursor() as cursor:
                for table in (
                    "audit_auditlog",
                    "farm_birdmovement",
                    "finance_financialtransaction",
                    "finance_payment",
                    "sales_sale",
                    "users_user",
                ):
                    cursor.execute(f"SELECT count(*), coalesce(sum(id), 0) FROM {table}")
                    counts[table] = cursor.fetchone()
                cursor.execute("SELECT discount FROM sales_sale WHERE id=%s", [self.a.pk])
                counts["discount"] = cursor.fetchone()
            return counts

        before = snapshot()
        self.run_command()
        self.assertEqual(snapshot(), before)
