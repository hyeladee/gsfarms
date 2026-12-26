import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest import mock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, models, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from common import dates, validators
from common.errors import Conflict, DomainError, NotFound, ValidationFailed
from common.models import (
    ImmutableRowError,
    LedgerModel,
    RequestKeyModel,
    VoidMarkerModel,
)
from common.request_keys import run_once
from common.transactions import require_transaction


class ErrorTests(SimpleTestCase):
    def test_every_refusal_has_a_code_and_message(self):
        self.assertEqual(Conflict("overdraft", "No.").code, "overdraft")
        self.assertEqual(ValidationFailed("required", "No.", "name").field, "name")
        missing = NotFound("Sale", 7)
        self.assertEqual((missing.code, missing.entity, missing.id), ("not_found", "Sale", 7))
        self.assertIsInstance(missing, DomainError)


class ValueTests(SimpleTestCase):
    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(ValidationFailed) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_money(self):
        money = validators.clean_money
        self.assertEqual(str(money(Decimal("10.5"), "a")), "10.50")
        self.assertEqual(money(5, "a"), Decimal("5.00"))
        self.assertEqual(str(money(Decimal("-0"), "a", allow_zero=True)), "0.00")
        self.assertEqual(money(validators.MAX_MONEY, "a"), validators.MAX_MONEY)
        self.assertRefused("too_many_decimals", money, Decimal("1.005"), "a")
        self.assertRefused("too_many_decimals", money, Decimal("1.500"), "a")
        self.assertRefused("not_positive", money, Decimal("0"), "a")
        self.assertRefused("negative", money, Decimal("-1"), "a", allow_zero=True)
        self.assertRefused("too_large", money, validators.MAX_MONEY + Decimal("0.01"), "a")
        for bad in (1.5, "10", True, None, Decimal("NaN"), Decimal("Infinity")):
            with self.subTest(value=bad):
                self.assertRefused("invalid_type", money, bad, "a")

    def test_quantities(self):
        for good in (1, validators.MAX_QTY):
            self.assertEqual(validators.clean_quantity(good), good)
        for bad in (0, -1, validators.MAX_QTY + 1):
            self.assertRefused("out_of_range", validators.clean_quantity, bad)
        self.assertRefused("invalid_type", validators.clean_quantity, 1.0)
        self.assertRefused("invalid_type", validators.clean_quantity, True)
        self.assertEqual(validators.clean_signed_quantity(-5), -5)
        self.assertRefused("out_of_range", validators.clean_signed_quantity, 0)
        self.assertRefused(
            "out_of_range", validators.clean_signed_quantity, -validators.MAX_QTY - 1
        )

    def test_text_is_trimmed_before_it_is_checked(self):
        text = validators.clean_text
        self.assertEqual(text("  Ada ", "name", max_length=3), "Ada")
        self.assertEqual(text(None, "notes", max_length=10), "")
        self.assertRefused("required", text, "   ", "name", max_length=5, required=True)
        self.assertRefused("too_long", text, "abcd", "name", max_length=3)
        self.assertRefused("invalid_character", text, "a\x00b", "name", max_length=9)
        self.assertRefused("too_short", validators.clean_reason, "  ab  ")
        self.assertRefused("required", validators.clean_reason, None)

    def test_choice(self):
        self.assertEqual(validators.clean_choice("IN", ["IN", "OUT"], "d"), "IN")
        self.assertRefused("invalid_choice", validators.clean_choice, "in", ["IN"], "d")


class FarmDateTests(SimpleTestCase):
    TODAY = date(2026, 12, 12)

    def setUp(self):
        patcher = mock.patch("common.dates.today", return_value=self.TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def code_for(self, value, **kwargs):
        with self.assertRaises(ValidationFailed) as caught:
            dates.clean_farm_date(value, **kwargs)
        return caught.exception.code

    def test_window(self):
        self.assertEqual(dates.clean_farm_date(None), self.TODAY)
        week_ago = self.TODAY - timedelta(days=7)
        self.assertEqual(dates.clean_farm_date(week_ago), week_ago)
        self.assertEqual(self.code_for(week_ago - timedelta(days=1)), "date_too_old")
        self.assertEqual(self.code_for(self.TODAY + timedelta(days=1)), "date_in_future")
        self.assertEqual(self.code_for(datetime(2026, 12, 12, 9)), "invalid_type")

    def test_not_before(self):
        start = self.TODAY - timedelta(days=2)
        self.assertEqual(dates.clean_farm_date(start, not_before=start), start)
        self.assertEqual(
            self.code_for(start - timedelta(days=1), not_before=start),
            "date_too_early",
        )

    @override_settings(FARM_BACKDATE_DAYS=1)
    def test_window_follows_the_setting(self):
        self.assertEqual(self.code_for(self.TODAY - timedelta(days=2)), "date_too_old")


class MoneyDateTests(SimpleTestCase):
    TODAY = date(2026, 12, 12)

    def setUp(self):
        patcher = mock.patch("common.dates.today", return_value=self.TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def days_ago(self, number):
        return self.TODAY - timedelta(days=number)

    def code_for(self, value, **kwargs):
        kwargs.setdefault("locked_until", None)
        with self.assertRaises(ValidationFailed) as caught:
            dates.clean_money_date(value, **kwargs)
        return caught.exception.code

    def test_window(self):
        clean = dates.clean_money_date
        self.assertEqual(clean(None, locked_until=None), self.TODAY)
        self.assertEqual(clean(self.days_ago(30), locked_until=None), self.days_ago(30))
        self.assertEqual(self.code_for(self.days_ago(31)), "date_too_old")
        self.assertEqual(self.code_for(self.days_ago(-1)), "date_in_future")

    def test_locked_dates_are_refused(self):
        lock = self.days_ago(3)
        self.assertEqual(self.code_for(lock, locked_until=lock), "period_locked")
        self.assertEqual(
            self.code_for(self.days_ago(4), locked_until=lock), "period_locked"
        )
        after = self.days_ago(2)
        self.assertEqual(dates.clean_money_date(after, locked_until=lock), after)

    def test_not_before(self):
        self.assertEqual(
            self.code_for(self.days_ago(5), not_before=self.days_ago(4)),
            "date_too_early",
        )


class TodayTests(SimpleTestCase):
    def test_today_is_the_date_in_lagos(self):
        # 23:30 UTC on the 12th is already the 13th in Lagos (UTC+1).
        late = datetime.fromisoformat("2026-12-12T23:30:00+00:00")
        with mock.patch("django.utils.timezone.now", return_value=late):
            self.assertEqual(dates.today(), date(2026, 12, 13))


class AbstractBaseTests(TransactionTestCase):
    """
    The bases have no table of their own, so these tests make two small models,
    create their tables, and remove both afterwards.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        class LedgerRow(RequestKeyModel, LedgerModel):
            amount = models.IntegerField()

            class Meta:
                app_label = "web"

        class VoidRow(VoidMarkerModel):
            class Meta(VoidMarkerModel.Meta):
                app_label = "web"

        cls.LedgerRow, cls.VoidRow = LedgerRow, VoidRow
        with connection.schema_editor() as editor:
            editor.create_model(LedgerRow)
            editor.create_model(VoidRow)

    @classmethod
    def tearDownClass(cls):
        with connection.schema_editor() as editor:
            editor.delete_model(cls.VoidRow)
            editor.delete_model(cls.LedgerRow)
        for name in ("ledgerrow", "voidrow"):
            del apps.all_models["web"][name]
        apps.clear_cache()
        super().tearDownClass()

    def make_user(self):
        return get_user_model().objects.create_user(
            username="ada", email="ada@example.com", password="x" * 20
        )

    def test_ledger_rows_cannot_be_changed_or_deleted(self):
        rows = self.LedgerRow.objects
        row = rows.create(amount=1)
        row.amount = 2
        attempts = {
            "save": row.save,
            "delete": row.delete,
            "queryset update": lambda: rows.filter(pk=row.pk).update(amount=2),
            "queryset delete": lambda: rows.all().delete(),
            "bulk_update": lambda: rows.bulk_update([row], ["amount"]),
            "bulk upsert": lambda: rows.bulk_create(
                [self.LedgerRow(pk=row.pk, amount=2)],
                update_conflicts=True,
                update_fields=["amount"],
                unique_fields=["id"],
            ),
            "update_or_create": lambda: rows.update_or_create(
                pk=row.pk, defaults={"amount": 2}
            ),
        }
        for name, attempt in attempts.items():
            with self.subTest(name), self.assertRaises(ImmutableRowError):
                attempt()
        self.assertEqual(rows.get().amount, 1)

    def test_a_new_object_cannot_overwrite_an_existing_row(self):
        row = self.LedgerRow.objects.create(amount=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.LedgerRow(pk=row.pk, amount=99, created_at=row.created_at).save()
        self.assertEqual(self.LedgerRow.objects.get().amount, 1)

    def test_void_once_only(self):
        user = self.make_user()
        row = self.VoidRow.objects.create()
        with self.assertRaises(RuntimeError):  # no transaction
            row.mark_voided(user=user, reason="typo")
        stale = self.VoidRow.objects.get(pk=row.pk)
        with transaction.atomic():
            row.mark_voided(user=user, reason="  typo ")
        row = self.VoidRow.objects.get(pk=row.pk)
        self.assertEqual((row.status, row.void_reason, row.voided_by), ("VOIDED", "typo", user))
        with self.assertRaises(Conflict) as caught, transaction.atomic():
            stale.mark_voided(user=user, reason="again")
        self.assertEqual(caught.exception.code, "already_voided")
        with self.assertRaises(ImmutableRowError):
            row.save()

    def test_database_refuses_a_half_voided_row(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.VoidRow.objects.create(status="VOIDED")
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.VoidRow.objects.create(void_reason="stray")

    def test_same_request_key_makes_one_record(self):
        key = uuid.uuid4()
        calls = []

        def work():
            calls.append(1)
            return self.LedgerRow.objects.create(amount=1, request_key=key)

        first = run_once(self.LedgerRow, key, work)
        second = run_once(self.LedgerRow, str(key), work)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(len(calls), 1)

    def test_no_request_key_means_no_protection(self):
        for _ in range(2):
            run_once(self.LedgerRow, None, lambda: self.LedgerRow.objects.create(amount=1))
        self.assertEqual(self.LedgerRow.objects.count(), 2)

    def test_losing_a_race_returns_the_winners_record(self):
        for error in (Conflict("overpayment", "More than is owed."), IntegrityError()):
            key = uuid.uuid4()
            winner = self.LedgerRow(amount=1, request_key=key)

            def work():
                raise error

            # The "other request" commits after our first look, then we fail.
            winner.save()
            manager = self.LedgerRow._default_manager
            real_filter = manager.filter
            looks = []

            def filter_(**kwargs):
                looks.append(1)
                return manager.none() if len(looks) == 1 else real_filter(**kwargs)

            with mock.patch.object(manager, "filter", filter_):
                self.assertEqual(run_once(self.LedgerRow, key, work).pk, winner.pk)

    def test_a_real_failure_writes_nothing_and_is_raised(self):
        def work():
            self.LedgerRow.objects.create(amount=1)
            raise Conflict("insufficient_stock", "Not enough.")

        with self.assertRaises(Conflict):
            run_once(self.LedgerRow, uuid.uuid4(), work)
        self.assertEqual(self.LedgerRow.objects.count(), 0)

    def test_require_transaction(self):
        with self.assertRaises(RuntimeError):
            require_transaction()
        with transaction.atomic():
            require_transaction()
