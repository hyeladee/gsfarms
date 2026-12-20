import threading
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.apps import apps
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from django.db.utils import DatabaseError
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from finance import selectors, services
from finance.models import FinancialAccount
from finance.testing import FinanceTestCase, make_user
from users import roles

D = Decimal


class AccountTestCase(FinanceTestCase):
    def make(self, name="Main bank", type="BANK", opening="0.00", user=None, **kwargs):
        return services.create_financial_account(
            name, type, D(opening), user or self.accountant, **kwargs
        )

    def refused(self, error, code, field, function, *args, **kwargs):
        with self.assertRaises(error) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        if error is ValidationFailed:
            self.assertEqual(caught.exception.field, field)
        return caught.exception

    def audit(self):
        return list(AuditLog.objects.order_by("id"))


class CreateAccountTests(AccountTestCase):
    def test_creates_an_active_account_and_logs_it(self):
        account = self.make("Main bank", "BANK", "125000.50")
        account.refresh_from_db()
        self.assertEqual(
            (account.name, account.type, account.opening_balance, account.is_active),
            ("Main bank", "BANK", D("125000.50"), True),
        )
        self.assertEqual(account.opening_date, self.today)
        (entry,) = self.audit()
        self.assertEqual((entry.action, entry.entity_type), ("CREATE", "FINANCIAL_ACCOUNT"))
        self.assertEqual((entry.entity_id, entry.user), (account.pk, self.accountant))
        self.assertEqual(
            entry.changed_values,
            {
                "name": "Main bank",
                "type": "BANK",
                "opening_balance": "125000.50",
                "opening_date": self.today.isoformat(),
                "is_active": True,
            },
        )

    def test_a_zero_opening_balance_is_allowed(self):
        self.assertEqual(self.make(opening="0").opening_balance, 0)

    def test_the_name_is_trimmed(self):
        self.assertEqual(self.make("  Cash box  ", "CASH").name, "Cash box")

    def test_an_opening_date_far_in_the_past_is_allowed(self):
        # No 30-day limit: the move from Excel opens accounts on the cutover day,
        # and an account can be older than that.
        day = self.today - timedelta(days=400)
        self.assertEqual(self.make(opening_date=day).opening_date, day)

    def test_today_is_allowed_and_the_future_is_not(self):
        self.make("A", opening_date=self.today)
        self.refused(
            ValidationFailed, "date_in_future", "opening_date",
            self.make, "B", opening_date=self.today + timedelta(days=1),
        )

    def test_an_opening_date_must_be_a_date(self):
        for value in ("2026-01-01", 5, datetime.now()):
            with self.subTest(value=value):
                self.refused(
                    ValidationFailed, "invalid_type", "opening_date",
                    self.make, "A", opening_date=value,
                )

    def test_a_name_is_required_and_limited(self):
        for value, code in ((None, "required"), ("", "required"), ("   ", "required"), ("x" * 121, "too_long")):
            with self.subTest(value=value):
                self.refused(ValidationFailed, code, "name", self.make, value)
        self.assertEqual(self.make("x" * 120).name, "x" * 120)

    def test_the_type_must_be_listed(self):
        for value in ("CHEQUE", "bank", None, "", 3):
            with self.subTest(value=value):
                self.refused(ValidationFailed, "invalid_choice", "type", self.make, "A", value)
        for value in ("CASH", "BANK", "POS"):
            self.make(f"Account {value}", value)

    def test_the_opening_balance_follows_the_money_rules(self):
        cases = (
            (D("-1"), "negative"),
            (D("1.234"), "too_many_decimals"),
            (1.5, "invalid_type"),
            (True, "invalid_type"),
            ("10", "invalid_type"),
            (None, "invalid_type"),
            (10**12, "too_large"),
        )
        for value, code in cases:
            with self.subTest(value=value):
                self.refused(
                    ValidationFailed, code, "opening_balance",
                    services.create_financial_account, "A", "BANK", value, self.admin,
                )
        self.assertEqual(FinancialAccount.objects.count(), 0)

    def test_a_name_used_by_another_account_is_refused_ignoring_case(self):
        first = self.make("Main bank")
        for name in ("Main bank", "MAIN BANK", "  main bank "):
            with self.subTest(name=name):
                error = self.refused(Conflict, "account_name_taken", None, self.make, name)
                self.assertIn("Main bank", error.message)
                self.assertIn(str(first.pk), error.message)
        self.assertEqual(FinancialAccount.objects.count(), 1)

    def test_a_failure_leaves_no_audit_entry(self):
        self.make("Main bank")
        before = AuditLog.objects.count()
        with self.assertRaises(Conflict):
            self.make("main bank")
        with self.assertRaises(ValidationFailed):
            self.make("Other", "CHEQUE")
        self.assertEqual(AuditLog.objects.count(), before)

    def test_admin_and_accountant_may_create(self):
        self.make("A", user=self.admin)
        self.make("B", user=self.accountant)

    def test_other_roles_are_refused(self):
        for role in (
            roles.FARM_MANAGER,
            roles.FARM_STAFF,
            roles.SALES_MANAGER,
            roles.SALES_STAFF,
            roles.VIEWER,
        ):
            with self.subTest(role=role):
                with self.assertRaises(PermissionDenied):
                    self.make(user=make_user(role.replace(" ", "_"), role))
        with self.assertRaises(PermissionDenied):
            self.make(user=make_user("nobody"))
        self.assertEqual(FinancialAccount.objects.count(), 0)
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_the_permission_is_checked_before_the_values(self):
        with self.assertRaises(PermissionDenied):
            services.create_financial_account("", "nope", -1, make_user("nobody"))


class DatabaseRuleTests(AccountTestCase):
    """The second line of defence (§2.4.5)."""

    def create(self, **fields):
        values = dict(
            name="A", type="BANK", opening_balance=D("0"), opening_date=self.today
        )
        values.update(fields)
        with transaction.atomic():
            return FinancialAccount.objects.create(**values)

    def test_a_blank_name_is_refused(self):
        with self.assertRaises(IntegrityError):
            self.create(name="")

    def test_a_negative_opening_balance_is_refused(self):
        with self.assertRaises(IntegrityError):
            self.create(opening_balance=D("-0.01"))

    def test_a_name_is_unique_ignoring_case(self):
        self.create(name="Main bank")
        with self.assertRaises(IntegrityError):
            self.create(name="MAIN BANK")


class UpdateAccountTests(AccountTestCase):
    def setUp(self):
        super().setUp()
        self.account = self.make("Main bank", "BANK", "1000.00")
        # Rows written by the create above are not part of what a test checks.
        self.seen = AuditLog.objects.count()

    def update(self, changes, user=None, account=None):
        return services.update_financial_account(
            (account or self.account).pk, changes, user or self.accountant
        )

    def new_entries(self):
        return self.audit()[self.seen:]

    def test_changes_the_name_and_logs_the_difference(self):
        account = self.update({"name": "Zenith bank"})
        account.refresh_from_db()
        self.assertEqual(account.name, "Zenith bank")
        (entry,) = self.new_entries()
        self.assertEqual((entry.action, entry.entity_type), ("UPDATE", "FINANCIAL_ACCOUNT"))
        self.assertEqual(
            entry.changed_values, {"name": {"from": "Main bank", "to": "Zenith bank"}}
        )

    def test_changes_the_opening_figures_while_there_are_no_transactions(self):
        day = self.today - timedelta(days=3)
        account = self.update({"opening_balance": D("2500.00"), "opening_date": day})
        account.refresh_from_db()
        self.assertEqual((account.opening_balance, account.opening_date), (D("2500.00"), day))
        (entry,) = self.new_entries()
        self.assertEqual(
            entry.changed_values,
            {
                "opening_balance": {"from": "1000.00", "to": "2500.00"},
                "opening_date": {
                    "from": self.today.isoformat(),
                    "to": day.isoformat(),
                },
            },
        )

    def test_only_the_fields_that_differ_are_logged(self):
        self.update({"name": "Renamed", "opening_balance": D("1000.00"), "is_active": True})
        (entry,) = self.new_entries()
        self.assertEqual(list(entry.changed_values), ["name"])

    def test_a_key_left_out_is_not_changed(self):
        self.update({"name": "Renamed"})
        self.account.refresh_from_db()
        self.assertEqual(
            (self.account.opening_balance, self.account.is_active, self.account.type),
            (D("1000.00"), True, "BANK"),
        )

    def test_the_type_never_changes(self):
        self.refused(ValidationFailed, "unknown_field", "type", self.update, {"type": "CASH"})
        self.account.refresh_from_db()
        self.assertEqual(self.account.type, "BANK")

    def test_a_key_that_is_not_in_the_shape_is_refused(self):
        for key in ("status", "id", "created_at", "balance"):
            with self.subTest(key=key):
                self.refused(ValidationFailed, "unknown_field", key, self.update, {key: 1})

    def test_no_key_may_be_sent_as_none(self):
        for key in ("name", "is_active", "opening_balance", "opening_date"):
            with self.subTest(key=key):
                self.refused(ValidationFailed, "required", key, self.update, {key: None})

    def test_nothing_to_change_is_refused(self):
        for changes in (
            {},
            {"name": "Main bank"},
            {"name": "  Main bank  "},
            {"opening_balance": D("1000"), "is_active": True},
            {"opening_date": self.today},
        ):
            with self.subTest(changes=changes):
                self.refused(ValidationFailed, "nothing_to_change", None, self.update, changes)
        self.assertEqual(self.new_entries(), [])

    def test_values_follow_the_same_rules_as_create(self):
        self.refused(ValidationFailed, "required", "name", self.update, {"name": "  "})
        self.refused(ValidationFailed, "too_long", "name", self.update, {"name": "x" * 121})
        self.refused(ValidationFailed, "negative", "opening_balance", self.update, {"opening_balance": D("-5")})
        self.refused(ValidationFailed, "too_many_decimals", "opening_balance", self.update, {"opening_balance": D("1.001")})
        self.refused(ValidationFailed, "invalid_type", "opening_balance", self.update, {"opening_balance": 1.5})
        self.refused(ValidationFailed, "date_in_future", "opening_date", self.update, {"opening_date": self.today + timedelta(days=1)})
        self.refused(ValidationFailed, "invalid_type", "is_active", self.update, {"is_active": "no"})
        self.refused(ValidationFailed, "invalid_type", "is_active", self.update, {"is_active": 0})
        self.assertEqual(self.new_entries(), [])

    def test_a_bad_value_wins_over_a_good_one_and_nothing_is_saved(self):
        self.refused(
            ValidationFailed, "negative", "opening_balance",
            self.update, {"name": "Renamed", "opening_balance": D("-1")},
        )
        self.account.refresh_from_db()
        self.assertEqual(self.account.name, "Main bank")

    def test_a_name_used_by_another_account_is_refused_ignoring_case(self):
        other = self.make("Cash box", "CASH")
        error = self.refused(Conflict, "account_name_taken", None, self.update, {"name": "CASH BOX"})
        self.assertIn(str(other.pk), error.message)

    def test_an_account_may_change_the_case_of_its_own_name(self):
        self.assertEqual(self.update({"name": "MAIN BANK"}).name, "MAIN BANK")

    def test_the_opening_figures_are_locked_once_there_are_transactions(self):
        with mock.patch("finance.services.account_has_transactions", return_value=True):
            for changes in (
                {"opening_balance": D("5")},
                {"opening_date": self.today - timedelta(days=1)},
                {"name": "Renamed", "opening_balance": D("5")},
            ):
                with self.subTest(changes=changes):
                    self.refused(Conflict, "account_has_transactions", None, self.update, changes)
            self.account.refresh_from_db()
            self.assertEqual(self.account.name, "Main bank")
            # A name and the active flag are not opening figures.
            self.assertEqual(self.update({"name": "Renamed"}).name, "Renamed")
            # Sending the same opening value is "nothing changed", not a conflict.
            self.refused(ValidationFailed, "nothing_to_change", None, self.update, {"opening_balance": D("1000.00")})

    def test_the_transactions_check_runs_after_the_account_is_locked(self):
        order = []
        real_lock = services.acquire_account_lock

        def lock(ids):
            order.append("lock")
            return real_lock(ids)

        def has(account_id):
            order.append("check")
            return False

        with mock.patch("finance.services.acquire_account_lock", lock), mock.patch(
            "finance.services.account_has_transactions", has
        ):
            self.update({"opening_balance": D("1")})
        self.assertEqual(order, ["lock", "check"])

    def test_an_account_with_money_cannot_be_deactivated_by_update(self):
        self.refused(Conflict, "account_balance_not_zero", None, self.update, {"is_active": False})
        self.account.refresh_from_db()
        self.assertTrue(self.account.is_active)

    def test_one_call_may_zero_the_balance_and_deactivate(self):
        account = self.update({"opening_balance": D("0"), "is_active": False})
        account.refresh_from_db()
        self.assertEqual((account.opening_balance, account.is_active), (0, False))

    def test_an_inactive_account_cannot_be_given_money_by_update(self):
        self.update({"opening_balance": D("0"), "is_active": False})
        self.refused(Conflict, "account_balance_not_zero", None, self.update, {"opening_balance": D("10")})
        # ... unless it is reactivated in the same call.
        account = self.update({"opening_balance": D("10"), "is_active": True})
        self.assertEqual((account.opening_balance, account.is_active), (10, True))

    def test_reactivating_needs_nothing(self):
        self.update({"opening_balance": D("0"), "is_active": False})
        self.assertTrue(self.update({"is_active": True}).is_active)

    def test_an_inactive_account_with_money_left_by_a_void_can_still_be_renamed(self):
        self.update({"opening_balance": D("0"), "is_active": False})
        with mock.patch("finance.services.account_current_balance", return_value=D("50")):
            self.assertEqual(self.update({"name": "Old bank"}).name, "Old bank")

    def test_a_missing_account_is_not_found(self):
        with self.assertRaises(NotFound):
            services.update_financial_account(999999, {"name": "x"}, self.admin)

    def test_a_failure_leaves_no_audit_entry(self):
        with self.assertRaises(ValidationFailed):
            self.update({"opening_balance": D("-1")})
        with self.assertRaises(Conflict):
            self.update({"is_active": False})
        self.assertEqual(self.new_entries(), [])

    def test_admin_and_accountant_may_update_and_other_roles_may_not(self):
        self.update({"name": "One"}, user=self.admin)
        self.update({"name": "Two"}, user=self.accountant)
        for role in (roles.FARM_MANAGER, roles.FARM_STAFF, roles.SALES_MANAGER, roles.SALES_STAFF, roles.VIEWER):
            with self.subTest(role=role):
                with self.assertRaises(PermissionDenied):
                    self.update({"name": "Three"}, user=make_user(role.replace(" ", "_"), role))
        self.account.refresh_from_db()
        self.assertEqual(self.account.name, "Two")


class DeactivateAccountTests(AccountTestCase):
    def setUp(self):
        super().setUp()
        self.account = self.make("Cash box", "CASH", "0.00")
        self.seen = AuditLog.objects.count()

    def deactivate(self, account=None, user=None):
        return services.deactivate_financial_account(
            (account or self.account).pk, user or self.accountant
        )

    def test_deactivates_an_account_with_a_zero_balance_and_logs_it(self):
        account = self.deactivate()
        account.refresh_from_db()
        self.assertFalse(account.is_active)
        (entry,) = self.audit()[self.seen:]
        self.assertEqual((entry.action, entry.entity_type), ("UPDATE", "FINANCIAL_ACCOUNT"))
        self.assertEqual(entry.changed_values, {"is_active": {"from": True, "to": False}})

    def test_an_account_with_money_is_refused(self):
        account = self.make("Main bank", "BANK", "10.00")
        self.refused(Conflict, "account_balance_not_zero", None, self.deactivate, account)
        account.refresh_from_db()
        self.assertTrue(account.is_active)
        self.assertEqual(AuditLog.objects.count(), self.seen + 1)  # only the create above

    def test_the_balance_is_read_with_the_account_locked(self):
        order = []
        real_lock = services.acquire_account_lock

        def lock(ids):
            order.append("lock")
            return real_lock(ids)

        def balance(account_id):
            order.append("balance")
            return D("0")

        with mock.patch("finance.services.acquire_account_lock", lock), mock.patch(
            "finance.services.account_current_balance", balance
        ):
            self.deactivate()
        self.assertEqual(order, ["lock", "balance"])

    def test_an_inactive_account_cannot_be_deactivated_again(self):
        self.deactivate()
        self.refused(Conflict, "already_inactive", None, self.deactivate)

    def test_a_missing_account_is_not_found(self):
        with self.assertRaises(NotFound):
            services.deactivate_financial_account(999999, self.admin)

    def test_admin_and_accountant_may_and_other_roles_may_not(self):
        for role in (roles.FARM_MANAGER, roles.FARM_STAFF, roles.SALES_MANAGER, roles.SALES_STAFF, roles.VIEWER):
            with self.subTest(role=role):
                with self.assertRaises(PermissionDenied):
                    self.deactivate(user=make_user(role.replace(" ", "_"), role))
        self.account.refresh_from_db()
        self.assertTrue(self.account.is_active)
        self.deactivate(user=self.admin)


class AcquireAccountLockTests(AccountTestCase):
    def test_returns_the_locked_accounts_by_id(self):
        a, b = self.make("A"), self.make("B", "CASH")
        with transaction.atomic():
            locked = services.acquire_account_lock([b.pk, a.pk, b.pk])
        self.assertEqual(list(locked), [a.pk, b.pk])
        self.assertEqual(locked[b.pk].name, "B")

    def test_a_missing_account_is_not_found(self):
        a = self.make("A")
        with transaction.atomic():
            with self.assertRaises(NotFound) as caught:
                services.acquire_account_lock([a.pk, 999999])
        self.assertEqual((caught.exception.entity, caught.exception.id), ("FinancialAccount", 999999))

    def test_the_rows_are_locked_in_ascending_id(self):
        a, b = self.make("A"), self.make("B")
        with transaction.atomic(), CaptureQueriesContext(connection) as queries:
            services.acquire_account_lock([b.pk, a.pk])
        sql = queries.captured_queries[0]["sql"]
        self.assertIn("FOR UPDATE", sql)
        self.assertIn('ORDER BY "finance_financialaccount"."id"', sql)

    def test_nothing_to_lock_is_fine(self):
        with transaction.atomic():
            self.assertEqual(services.acquire_account_lock([]), {})


class ReadingTests(AccountTestCase):
    def test_the_balance_is_the_opening_balance_before_any_transaction(self):
        account = self.make("A", opening="321.45")
        self.assertEqual(selectors.account_current_balance(account.pk), D("321.45"))
        self.assertFalse(selectors.account_has_transactions(account.pk))

    def test_the_balance_of_a_missing_account_is_not_found(self):
        with self.assertRaises(NotFound):
            selectors.account_current_balance(999999)

    def test_the_placeholder_selectors_are_replaced_in_step_14(self):
        # account_has_transactions and account_current_balance return the
        # opening balance only because FinancialTransaction does not exist yet.
        # When step 14 adds it, this test fails: make both selectors read the
        # ledger (doc §7.2), then change the tests that patch them to use real
        # transactions, and delete this test.
        names = {model.__name__ for model in apps.get_app_config("finance").get_models()}
        self.assertNotIn("FinancialTransaction", names)


class RoleTests(AccountTestCase):
    def held(self, role):
        return {
            f"{p.content_type.app_label}.{p.codename}"
            for p in Group.objects.get(name=role).permissions.all()
        }

    def test_who_holds_which_account_permission(self):
        edit = {"finance.add_financialaccount", "finance.change_financialaccount", "finance.view_financialaccount"}
        for role in (roles.ADMIN, roles.ACCOUNTANT):
            with self.subTest(role=role):
                self.assertTrue(edit <= self.held(role))
        self.assertIn("finance.view_financialaccount", self.held(roles.VIEWER))
        for role in (roles.FARM_MANAGER, roles.FARM_STAFF, roles.SALES_MANAGER, roles.SALES_STAFF):
            with self.subTest(role=role):
                self.assertFalse({p for p in self.held(role) if p.endswith("financialaccount")})
        self.assertFalse(
            {"finance.add_financialaccount", "finance.change_financialaccount"} & self.held(roles.VIEWER)
        )

    def test_nobody_holds_delete(self):
        for role in Group.objects.all():
            self.assertNotIn("finance.delete_financialaccount", self.held(role.name))


class ConcurrencyTests(TransactionTestCase):
    """Two real connections, as two web requests would be (principle 7)."""

    def setUp(self):
        call_command("setup_roles", stdout=StringIO())
        self.admin = make_user("admin", roles.ADMIN)
        self.today = today()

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

    def test_two_requests_cannot_both_create_the_same_name(self):
        for round_ in range(5):
            name = f"Main bank {round_}"
            results = self.run_threads(
                lambda: services.create_financial_account(name, "BANK", D("0"), self.admin),
                lambda: services.create_financial_account(name.upper(), "BANK", D("0"), self.admin),
            )
            kinds = sorted(kind for kind, _ in results)
            self.assertEqual(kinds, ["error", "ok"], results)
            error = next(value for kind, value in results if kind == "error")
            self.assertIsInstance(error, Conflict)
            self.assertEqual(error.code, "account_name_taken")
            self.assertEqual(FinancialAccount.objects.filter(name__iexact=name).count(), 1)
        self.assertEqual(AuditLog.objects.filter(entity_type="FINANCIAL_ACCOUNT").count(), 5)

    def test_a_locked_account_blocks_another_request_but_not_other_accounts(self):
        a = services.create_financial_account("A", "BANK", D("0"), self.admin)
        b = services.create_financial_account("B", "CASH", D("0"), self.admin)

        def try_lock(account_id):
            def work():
                with transaction.atomic():
                    list(
                        FinancialAccount.objects.select_for_update(nowait=True).filter(pk=account_id)
                    )
                return True

            return work

        with transaction.atomic():
            services.acquire_account_lock([a.pk])
            blocked, free = self.run_threads(try_lock(a.pk), try_lock(b.pk))
        self.assertEqual(blocked[0], "error")
        self.assertIsInstance(blocked[1], DatabaseError)
        self.assertEqual(free, ("ok", True))
        # Free again once the transaction has ended.
        (again,) = self.run_threads(try_lock(a.pk))
        self.assertEqual(again, ("ok", True))

    def test_requests_that_lock_the_same_accounts_in_any_order_do_not_deadlock(self):
        a = services.create_financial_account("A", "BANK", D("0"), self.admin)
        b = services.create_financial_account("B", "CASH", D("0"), self.admin)

        def hold(ids):
            def work():
                with transaction.atomic():
                    services.acquire_account_lock(ids)
                    threading.Event().wait(0.2)
                return True

            return work

        results = self.run_threads(hold([a.pk, b.pk]), hold([b.pk, a.pk]), hold([a.pk, b.pk]))
        self.assertEqual(results, [("ok", True)] * 3)

    def test_deactivating_waits_for_a_request_that_holds_the_account(self):
        account = services.create_financial_account("A", "BANK", D("0"), self.admin)
        started = threading.Event()
        order = []

        def holder():
            with transaction.atomic():
                services.acquire_account_lock([account.pk])
                started.set()
                threading.Event().wait(0.5)
                order.append("holder done")
            return True

        def deactivator():
            started.wait(10)
            services.deactivate_financial_account(account.pk, self.admin)
            order.append("deactivated")
            return True

        results = self.run_threads(holder, deactivator)
        self.assertEqual(results, [("ok", True), ("ok", True)])
        self.assertEqual(order, ["holder done", "deactivated"])

    def test_acquire_account_lock_refuses_to_run_outside_a_transaction(self):
        with self.assertRaises(RuntimeError):
            services.acquire_account_lock([1])
