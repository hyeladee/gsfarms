from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.db import transaction
from django.db.models import ProtectedError
from django.test import TestCase, TransactionTestCase

from audit.changes import field_changes
from audit.models import AuditLog
from audit.services import log_event
from common.models import ImmutableRowError

User = get_user_model()


def make_user(name="ada", **extra):
    return User.objects.create_user(
        username=name, email=f"{name}@example.com", password="x" * 20, **extra
    )


class LogEventTests(TestCase):
    def setUp(self):
        self.user = make_user()

    def test_writes_one_row(self):
        delta = {"first_name": {"from": "", "to": "Ada"}}
        entry = log_event(self.user, "UPDATE", self.user, delta)
        entry.refresh_from_db()
        self.assertEqual(
            (entry.user, entry.action, entry.entity_type, entry.entity_id),
            (self.user, "UPDATE", "USER", self.user.pk),
        )
        self.assertEqual(entry.changed_values, delta)
        self.assertIsNotNone(entry.created_at)

    def test_refuses_bad_input(self):
        inactive = make_user("off", is_active=False)
        cases = {
            "no user": (None, "CREATE", self.user, None),
            "anonymous": (AnonymousUser(), "CREATE", self.user, None),
            "inactive": (inactive, "CREATE", self.user, None),
            "unknown action": (self.user, "HACK", self.user, None),
            "unaudited model": (
                self.user,
                "CREATE",
                Group.objects.create(name="g"),
                None,
            ),
            "unsaved record": (self.user, "CREATE", User(username="new"), None),
            "money not as text": (self.user, "UPDATE", self.user, {"a": Decimal("1")}),
            "date not as text": (self.user, "UPDATE", self.user, {"a": date.today()}),
            "not a number": (self.user, "UPDATE", self.user, {"a": float("nan")}),
            "not a dictionary": (self.user, "UPDATE", self.user, ["a"]),
        }
        for name, args in cases.items():
            with self.subTest(name), self.assertRaises((TypeError, ValueError)):
                log_event(*args)
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_rows_cannot_be_changed_or_deleted(self):
        entry = log_event(self.user, "CREATE", self.user)
        entry.action = "VOID"
        for attempt in (entry.save, entry.delete, AuditLog.objects.all().delete):
            with self.assertRaises(ImmutableRowError):
                attempt()
        with self.assertRaises(ImmutableRowError):
            AuditLog.objects.update(action="VOID")

    def test_a_user_with_history_cannot_be_deleted(self):
        log_event(self.user, "CREATE", self.user)
        with self.assertRaises(ProtectedError):
            self.user.delete()


class AtomicAuditTests(TransactionTestCase):
    """TransactionTestCase: no surrounding transaction, as in real use."""

    def test_refuses_to_run_outside_a_transaction(self):
        user = make_user()
        with self.assertRaises(RuntimeError):
            log_event(user, "CREATE", user)
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_change_and_audit_row_roll_back_together(self):
        user = make_user()
        # The audit write fails, so the change is undone.
        with self.assertRaises(ValueError), transaction.atomic():
            User.objects.filter(pk=user.pk).update(first_name="Changed")
            log_event(user, "NOT-AN-ACTION", user)
        user.refresh_from_db()
        self.assertEqual(user.first_name, "")
        # The change fails after the audit write, so the audit row is undone.
        with self.assertRaises(KeyError), transaction.atomic():
            log_event(user, "UPDATE", user)
            raise KeyError("later failure")
        self.assertEqual(AuditLog.objects.count(), 0)


class FieldChangeTests(TestCase):
    def test_only_changed_fields_as_plain_json(self):
        before = {"name": "Ada", "price": Decimal("5"), "day": date(2026, 1, 1)}
        after = {"name": "Ada", "price": Decimal("6.5"), "day": date(2026, 1, 2)}
        self.assertEqual(
            field_changes(before, after),
            {
                "price": {"from": "5.00", "to": "6.50"},
                "day": {"from": "2026-01-01", "to": "2026-01-02"},
            },
        )
