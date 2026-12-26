"""Step 19: CustomerOpeningBalance, record and void, and its figures (§6)."""

import threading
import uuid
from decimal import Decimal
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connections, transaction
from django.test import TransactionTestCase

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from common.models import ImmutableRowError
from farm.models import BirdMovement
from finance import services as finance_services
from finance.models import FinancialTransaction
from sales import selectors, services
from sales.models import CustomerOpeningBalance, Sale
from sales.tests.testing import SalesTestCase

D = Decimal


class OpeningBalanceTestCase(SalesTestCase):
    def record(self, amount="120000.00", notes="Excel balance", user=None, customer=None, **kwargs):
        return services.record_opening_balance(
            (customer or self.customer).pk, D(amount), notes, user or self.manager, **kwargs
        )

    def written(self):
        return (
            CustomerOpeningBalance.objects.count(),
            AuditLog.objects.count(),
            BirdMovement.objects.count(),
            FinancialTransaction.objects.count(),
            Sale.objects.count(),
        )

    def refused(self, error, code, call, field=None):
        before = self.written()
        with self.assertRaises(error) as caught:
            call()
        if code:
            self.assertEqual(caught.exception.code, code)
        if field:
            self.assertEqual(caught.exception.field, field)
        self.assertEqual(self.written(), before)


class RecordOpeningBalanceTests(OpeningBalanceTestCase):
    def test_it_records_what_is_owed_and_moves_nothing(self):
        before = self.written()
        record = self.record(notes="  Excel balance  ")
        self.assertEqual(
            (record.customer, record.amount, record.date, record.status, record.notes, record.created_by),
            (self.customer, D("120000.00"), today(), "POSTED", "Excel balance", self.manager),
        )
        after = self.written()
        self.assertEqual(after[0], before[0] + 1)
        self.assertEqual(after[1], before[1] + 1)
        self.assertEqual(after[2:], before[2:])  # no birds, no money, no sale

    def test_the_audit_entry_says_what_was_recorded(self):
        record = self.record()
        entry = AuditLog.objects.get(entity_type="OPENING_BALANCE", entity_id=record.pk)
        self.assertEqual(entry.action, "CREATE")
        self.assertEqual(entry.user, self.manager)

    def test_a_customer_has_one_posted_balance_at_a_time(self):
        first = self.record()
        self.refused(Conflict, "opening_balance_exists", lambda: self.record("5.00"))
        self.record(customer=self.other_customer)  # another customer is fine
        services.void_opening_balance(first.pk, "Wrong amount", self.manager)
        again = self.record("100000.00")  # a voided one does not count
        self.assertEqual(again.status, "POSTED")
        self.assertEqual(CustomerOpeningBalance.objects.filter(customer=self.customer).count(), 2)

    def test_bad_input(self):
        for amount in ("0", "-1", "1.001"):
            self.refused(ValidationFailed, None, lambda: self.record(amount), "amount")
        self.refused(ValidationFailed, "required", lambda: self.record(notes="  "), "notes")
        self.refused(ValidationFailed, "too_short", lambda: self.record(notes="ok"), "notes")
        for bad in (True, "1", 1.5, None):
            self.refused(
                ValidationFailed, "invalid_type",
                lambda: services.record_opening_balance(bad, D("1"), "Excel", self.manager),
            )

    def test_the_customer_must_exist(self):
        self.refused(
            NotFound, None,
            lambda: services.record_opening_balance(999999, D("1"), "Excel", self.manager),
        )

    def test_the_same_request_key_writes_once(self):
        key = uuid.uuid4()
        first = self.record(request_key=key)
        before = self.written()
        self.assertEqual(self.record(request_key=key).pk, first.pk)
        self.assertEqual(self.written(), before)

    def test_a_bad_request_key_is_refused(self):
        self.refused(ValidationFailed, "invalid_request_key", lambda: self.record(request_key="nope"))

    def test_only_admin_and_sales_manager(self):
        for user in (self.staff, self.accountant, self.viewer, self.farm_staff):
            self.refused(PermissionDenied, None, lambda: self.record(user=user))
        self.record(user=self.admin)

    def test_a_failed_audit_undoes_the_record(self):
        before = self.written()
        with mock.patch.object(services, "log_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.record()
        self.assertEqual(self.written(), before)


class VoidOpeningBalanceTests(OpeningBalanceTestCase):
    def void(self, record, reason="Wrong amount", user=None):
        return services.void_opening_balance(record.pk, reason, user or self.manager)

    def test_the_debt_goes_away_and_history_stays(self):
        record = self.record()
        gone = self.void(record)
        self.assertEqual(
            (gone.status, gone.void_reason, gone.voided_by), ("VOIDED", "Wrong amount", self.manager)
        )
        self.assertIsNotNone(gone.voided_at)
        self.assertEqual(selectors.opening_balance_outstanding(record.pk), D("0.00"))
        self.assertEqual(CustomerOpeningBalance.objects.count(), 1)
        entry = AuditLog.objects.get(action="VOID", entity_id=record.pk)
        self.assertEqual(entry.entity_type, "OPENING_BALANCE")
        self.assertEqual(entry.changed_values["void_reason"], "Wrong amount")

    def test_only_once(self):
        record = self.record()
        self.void(record)
        self.refused(Conflict, "already_voided", lambda: self.void(record))

    def test_reason_and_missing_row_and_bad_id(self):
        record = self.record()
        self.refused(ValidationFailed, "required", lambda: self.void(record, " "), "reason")
        self.refused(NotFound, None, lambda: services.void_opening_balance(999999, "Wrong", self.manager))
        self.refused(
            ValidationFailed, "invalid_type",
            lambda: services.void_opening_balance(True, "Wrong", self.manager),
        )

    def test_only_admin_and_sales_manager(self):
        record = self.record()
        for user in (self.staff, self.accountant, self.viewer, self.farm_staff):
            self.refused(PermissionDenied, None, lambda: self.void(record, user=user))
        self.void(record, user=self.admin)

    def test_a_posted_payment_blocks_the_void_until_it_is_voided(self):
        record = self.record()
        account = finance_services.create_financial_account("Bank", "BANK", D("0"), self.admin)
        paid = finance_services.record_opening_balance_payment(
            record.pk, D("1.00"), account.pk, "BANK", self.manager
        )
        self.refused(Conflict, "opening_balance_has_payments", lambda: self.void(record))
        finance_services.void_payment(paid.pk, "Wrong customer", self.admin)
        self.assertEqual(self.void(record).status, "VOIDED")

    def test_a_failed_audit_undoes_the_void(self):
        record = self.record()
        before = self.written()
        with mock.patch.object(services, "log_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.void(record)
        self.assertEqual(self.written(), before)
        self.assertEqual(CustomerOpeningBalance.objects.get(pk=record.pk).status, "POSTED")


class OpeningBalanceFigureTests(OpeningBalanceTestCase):
    def pay(self, record, amount):
        account = finance_services.FinancialAccount.objects.filter(name="Bank").first() or (
            finance_services.create_financial_account("Bank", "BANK", D("0"), self.admin)
        )
        return finance_services.record_opening_balance_payment(
            record.pk, D(amount), account.pk, "BANK", self.manager
        )

    def figures(self, record):
        return (
            selectors.opening_balance_paid(record.pk),
            selectors.opening_balance_outstanding(record.pk),
            selectors.opening_balance_payment_status(record.pk),
        )

    def test_the_figures_follow_the_payments(self):
        record = self.record("1000.00")
        self.assertEqual(self.figures(record), (D("0.00"), D("1000.00"), "UNPAID"))
        first = self.pay(record, "400.00")
        self.assertEqual(self.figures(record), (D("400.00"), D("600.00"), "PARTIAL"))
        self.pay(record, "600.00")
        self.assertEqual(self.figures(record), (D("1000.00"), D("0.00"), "PAID"))
        finance_services.void_payment(first.pk, "Wrong", self.admin)
        self.assertEqual(self.figures(record), (D("600.00"), D("400.00"), "PARTIAL"))

    def test_a_voided_balance_owes_nothing(self):
        record = self.record("1000.00")
        services.void_opening_balance(record.pk, "Wrong amount", self.manager)
        self.assertEqual(self.figures(record), (D("0.00"), D("0.00"), "NOT_APPLICABLE"))

    def test_a_missing_balance_owes_nothing(self):
        self.assertEqual(
            (selectors.opening_balance_outstanding(999999), selectors.opening_balance_payment_status(999999)),
            (D("0.00"), "NOT_APPLICABLE"),
        )
        self.assertIsNone(selectors.get_opening_balance(999999))

    def test_it_never_enters_a_sale_figure(self):
        sale = services.create_draft_sale(self.customer.pk, self.staff)
        self.add_item(sale, 10, "100.00")
        services.confirm_sale(sale.pk, self.manager)
        record = self.record("5000.00")
        self.pay(record, "5000.00")
        self.assertEqual(selectors.amount_paid(sale.pk), D("0.00"))
        self.assertEqual(selectors.outstanding_balance(sale.pk), D("1000.00"))
        self.assertEqual(selectors.payment_status(sale.pk), "UNPAID")

    def test_get_opening_balance_gives_the_facts(self):
        record = self.record()
        info = selectors.get_opening_balance(record.pk)
        self.assertEqual(
            (info.id, info.customer_id, info.status, info.date),
            (record.pk, self.customer.pk, "POSTED", today()),
        )


class OpeningBalanceDatabaseTests(OpeningBalanceTestCase):
    def make(self, **kwargs):
        values = {
            "customer": self.customer, "amount": D("10.00"), "date": today(),
            "notes": "by hand", "created_by": self.admin,
        } | kwargs
        with transaction.atomic():
            return CustomerOpeningBalance.objects.create(**values)

    def test_the_amount_must_be_above_zero(self):
        for amount in (D("0"), D("-1")):
            with self.assertRaises(IntegrityError):
                self.make(amount=amount)

    def test_two_posted_rows_for_one_customer_are_refused_but_a_voided_one_is_fine(self):
        record = self.make()
        with self.assertRaises(IntegrityError):
            self.make()
        self.make(customer=self.other_customer)
        services.void_opening_balance(record.pk, "Wrong amount", self.manager)
        self.make()

    def test_the_void_fields_go_together(self):
        with self.assertRaises(IntegrityError):
            self.make(status="VOIDED")

    def test_a_posted_row_cannot_be_changed_or_deleted(self):
        record = self.make()
        for call in (record.save, record.delete):
            with self.assertRaises(ImmutableRowError):
                call()
        with self.assertRaises(ImmutableRowError):
            CustomerOpeningBalance.objects.all().update(amount=D("1"))
        with self.assertRaises(ImmutableRowError):
            CustomerOpeningBalance.objects.all().delete()

    def test_the_customer_is_protected_from_deletion(self):
        self.make()
        from django.db.models import ProtectedError
        from crm.models import Customer

        with self.assertRaises(ProtectedError):
            Customer.objects.filter(pk=self.customer.pk).delete()

    def test_the_admin_site_shows_the_rows_and_changes_nothing(self):
        from django.contrib import admin

        model_admin = admin.site._registry[CustomerOpeningBalance]
        self.assertFalse(model_admin.has_add_permission(None))
        self.assertFalse(model_admin.has_change_permission(None))
        self.assertFalse(model_admin.has_delete_permission(None))


class OpeningBalanceRolesTests(OpeningBalanceTestCase):
    def test_who_may_do_what(self):
        def held(user):
            return {
                name for name in ("record_opening_balance", "void_opening_balance", "view_customeropeningbalance")
                if user.has_perm(f"sales.{name}")
            }

        both = {"record_opening_balance", "void_opening_balance", "view_customeropeningbalance"}
        self.assertEqual(held(self.admin), both)
        self.assertEqual(held(self.manager), both)
        for user in (self.staff, self.accountant, self.viewer):
            self.assertEqual(held(user), {"view_customeropeningbalance"})
        self.assertEqual(held(self.farm_staff), set())


class OpeningBalanceConcurrencyTests(TransactionTestCase):
    """Two requests at once, on real connections (principle 7)."""

    def setUp(self):
        from io import StringIO

        from django.core.management import call_command

        from crm.services import create_customer
        from crm.shapes import CustomerData
        from sales.tests.testing import make_user
        from users import roles

        call_command("setup_roles", stdout=StringIO())
        self.manager = make_user("salesmanager", roles.SALES_MANAGER)
        self.admin = make_user("admin", roles.ADMIN)
        self.customer = create_customer(CustomerData(name="Ada"), self.admin)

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

    def test_two_requests_cannot_both_record_a_balance_for_one_customer(self):
        for _ in range(5):
            from crm.services import create_customer
            from crm.shapes import CustomerData

            customer = create_customer(CustomerData(name=f"C{uuid.uuid4().hex[:6]}"), self.admin)
            results = self.run_threads(
                lambda: services.record_opening_balance(customer.pk, D("10.00"), "Excel one", self.manager),
                lambda: services.record_opening_balance(customer.pk, D("20.00"), "Excel two", self.manager),
            )
            self.assertEqual(sorted(kind for kind, _ in results), ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertIsInstance(error, Conflict)
            self.assertEqual(error.code, "opening_balance_exists")
            self.assertEqual(
                CustomerOpeningBalance.objects.filter(customer=customer, status="POSTED").count(), 1
            )
