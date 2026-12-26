from datetime import datetime, timedelta
import threading

from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import IntegrityError, connection, connections, transaction
from django.test import TransactionTestCase
from io import StringIO

from audit.models import AuditLog
from common.dates import today
from common.errors import ValidationFailed
from common.models import ImmutableRowError
from finance import selectors, services
from finance.models import PeriodLock
from finance.tests.testing import FinanceTestCase, make_user
from users import roles

REASON = "March checked against the bank statement"


class SetLockDateTests(FinanceTestCase):
    def set(self, days_ago=10, reason=REASON, user=None):
        return services.set_lock_date(
            self.today - timedelta(days=days_ago), reason, user or self.admin
        )

    def assert_refused(self, code, field, *args, **kwargs):
        with self.assertRaises(ValidationFailed) as caught:
            services.set_lock_date(*args, **kwargs)
        self.assertEqual((caught.exception.code, caught.exception.field), (code, field))
        self.assertFalse(PeriodLock.objects.filter(reason__startswith="x-").exists())

    def test_there_is_no_lock_date_until_one_is_set(self):
        self.assertIsNone(selectors.lock_date())

    def test_sets_the_lock_date_and_logs_it(self):
        lock = self.set(10)
        self.assertEqual(selectors.lock_date(), self.today - timedelta(days=10))
        self.assertEqual((lock.reason, lock.created_by), (REASON, self.admin))
        entry = AuditLog.objects.get()
        self.assertEqual((entry.action, entry.entity_type), ("CREATE", "PERIOD_LOCK"))
        self.assertEqual(entry.entity_id, lock.pk)
        self.assertEqual(entry.user, self.admin)
        self.assertEqual(entry.changed_values["previous"], None)
        self.assertEqual(entry.changed_values["locked_until"], lock.locked_until.isoformat())

    def test_moving_the_date_keeps_the_history(self):
        self.set(10)
        self.set(20)  # moved back: reopens the period
        self.set(5)
        self.assertEqual(PeriodLock.objects.count(), 3)
        self.assertEqual(selectors.lock_date(), self.today - timedelta(days=5))
        last = AuditLog.objects.first()
        self.assertEqual(
            last.changed_values["previous"], (self.today - timedelta(days=20)).isoformat()
        )

    def test_accountant_can_too(self):
        self.set(3, user=self.accountant)
        self.assertEqual(selectors.lock_date(), self.today - timedelta(days=3))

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
                    self.set(user=make_user(role.replace(" ", "_"), role))
        with self.assertRaises(PermissionDenied):
            self.set(user=make_user("nobody"))
        self.assertEqual(PeriodLock.objects.count(), 0)

    def test_must_be_before_today(self):
        for days_ago in (0, -1, -30):
            with self.subTest(days_ago=days_ago):
                self.assert_refused(
                    "lock_date_not_past",
                    "locked_until",
                    self.today - timedelta(days=days_ago),
                    REASON,
                    self.admin,
                )
        self.assertEqual(PeriodLock.objects.count(), 0)

    def test_yesterday_is_allowed(self):
        self.set(1)
        self.assertEqual(selectors.lock_date(), self.today - timedelta(days=1))

    def test_must_differ_from_the_current_date(self):
        self.set(10)
        self.assert_refused(
            "lock_date_unchanged",
            "locked_until",
            self.today - timedelta(days=10),
            REASON,
            self.admin,
        )
        self.assertEqual(PeriodLock.objects.count(), 1)

    def test_must_be_a_date(self):
        for value in (None, "2026-01-01", 5, datetime.now()):
            with self.subTest(value=value):
                self.assert_refused(
                    "invalid_type", "locked_until", value, REASON, self.admin
                )

    def test_a_reason_is_required(self):
        for reason in (None, "", "   ", "ab"):
            with self.subTest(reason=reason):
                with self.assertRaises(ValidationFailed) as caught:
                    self.set(reason=reason)
                self.assertEqual(caught.exception.field, "reason")
        self.assertEqual(PeriodLock.objects.count(), 0)

    def test_a_failure_leaves_no_audit_entry(self):
        with self.assertRaises(ValidationFailed):
            self.set(days_ago=0)
        self.assertEqual(AuditLog.objects.count(), 0)


class LedgerTests(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.lock = services.set_lock_date(
            self.today - timedelta(days=5), REASON, self.admin
        )

    def test_rows_cannot_be_changed_or_deleted(self):
        self.lock.reason = "changed"
        for action in (
            self.lock.save,
            self.lock.delete,
            lambda: PeriodLock.objects.update(reason="x"),
            lambda: PeriodLock.objects.filter(pk=self.lock.pk).delete(),
            lambda: PeriodLock.objects.bulk_update([self.lock], ["reason"]),
        ):
            with self.assertRaises(ImmutableRowError):
                action()

    def test_the_database_refuses_a_blank_reason(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            PeriodLock.objects.create(
                locked_until=self.today - timedelta(days=9),
                reason="",
                created_by=self.admin,
            )


class AcquirePeriodLockTests(FinanceTestCase):
    def test_returns_the_lock_date(self):
        with transaction.atomic():
            self.assertIsNone(services.acquire_period_lock())
        services.set_lock_date(self.today - timedelta(days=4), REASON, self.admin)
        with transaction.atomic():
            self.assertEqual(
                services.acquire_period_lock(), self.today - timedelta(days=4)
            )


class OutsideTransactionTests(TransactionTestCase):
    """The lock functions refuse to run outside a transaction (§2.4.5)."""

    def test_refused_outside_a_transaction(self):
        with self.assertRaises(RuntimeError):
            services.acquire_period_lock()
        with self.assertRaises(RuntimeError):
            services._acquire_period_lock_exclusively()


class LockModeTests(TransactionTestCase):
    """
    Dated entries share the lock; set_lock_date() needs it alone (§7.3). A
    second connection tries to take the lock without waiting.
    """

    def try_lock_elsewhere(self, function):
        """Run `SELECT <function>(key)` on another connection: True if it got it."""
        result = []

        def work():
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute(
                        f"SELECT {function}(%s)", [services._PERIOD_LOCK_KEY]
                    )
                    result.append(cursor.fetchone()[0])
            finally:
                connections.close_all()

        thread = threading.Thread(target=work)
        thread.start()
        thread.join(10)
        self.assertEqual(len(result), 1)
        return result[0]

    def test_shared_holders_do_not_block_each_other_but_block_set_lock_date(self):
        with transaction.atomic():
            services.acquire_period_lock()
            self.assertTrue(self.try_lock_elsewhere("pg_try_advisory_xact_lock_shared"))
            self.assertFalse(self.try_lock_elsewhere("pg_try_advisory_xact_lock"))

    def test_set_lock_date_blocks_dated_entries(self):
        with transaction.atomic():
            services._acquire_period_lock_exclusively()
            self.assertFalse(self.try_lock_elsewhere("pg_try_advisory_xact_lock_shared"))
            self.assertFalse(self.try_lock_elsewhere("pg_try_advisory_xact_lock"))

    def test_the_lock_is_free_again_when_the_transaction_ends(self):
        with transaction.atomic():
            services._acquire_period_lock_exclusively()
        self.assertTrue(self.try_lock_elsewhere("pg_try_advisory_xact_lock"))
