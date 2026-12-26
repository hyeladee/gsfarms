import uuid
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from common.models import ImmutableRowError
from common.validators import MAX_QTY
from farm import selectors, services
from farm.models import BirdMovement, MortalityRecord
from farm.tests.testing import FarmTestCase, make_user
from users import roles
from users.services import may_view


class MortalityTestCase(FarmTestCase):
    def setUp(self):
        super().setUp()
        self.today = today()
        self.product = services.create_product("Broiler", self.manager)
        self.batch = services.create_batch(
            self.product.pk,
            "B-001",
            1000,
            self.today - timedelta(days=5),
            self.manager,
        )

    def record(self, qty=5, date=None, **kwargs):
        return services.record_mortality(
            kwargs.pop("batch_id", self.batch.pk), qty, date, self.manager, **kwargs
        )

    def counts(self):
        return (
            MortalityRecord.objects.count(),
            BirdMovement.objects.count(),
            AuditLog.objects.count(),
        )

    def assert_refused(self, error, code, call, *args, **kwargs):
        before = self.counts()
        live = selectors.live_quantity(self.batch.pk)
        with self.assertRaises(error) as caught:
            call(*args, **kwargs)
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.counts(), before)
        self.assertEqual(selectors.live_quantity(self.batch.pk), live)
        return caught.exception


class PermissionTests(MortalityTestCase):
    def test_who_may_record_void_and_adjust(self):
        can_record = {roles.ADMIN, roles.FARM_MANAGER, roles.FARM_STAFF}
        can_void = {roles.ADMIN, roles.FARM_MANAGER}
        can_adjust = {roles.ADMIN, roles.FARM_MANAGER}
        can_view = {roles.ADMIN, roles.FARM_MANAGER, roles.FARM_STAFF, roles.VIEWER}
        for number, role in enumerate(roles.ROLE_PERMISSIONS):
            with self.subTest(role=role):
                user = make_user(f"user{number}", role)
                existing = self.record(1)
                calls = {
                    "record": (
                        lambda: services.record_mortality(
                            self.batch.pk, 1, None, user
                        ),
                        can_record,
                    ),
                    "void": (
                        lambda: services.void_mortality(existing.pk, "mistake", user),
                        can_void,
                    ),
                    "adjust": (
                        lambda: services.adjust_stock(
                            self.batch.pk, 1, "recount", user
                        ),
                        can_adjust,
                    ),
                }
                for name, (call, allowed) in calls.items():
                    if role in allowed:
                        call()
                        continue
                    before = self.counts()
                    with self.assertLogs("users.services", "WARNING"):
                        with self.assertRaises(PermissionDenied):
                            call()
                    self.assertEqual(self.counts(), before, name)
                self.assertEqual(may_view(user, MortalityRecord), role in can_view)


class RecordMortalityTests(MortalityTestCase):
    def test_saves_the_record_and_the_movement(self):
        day = self.today - timedelta(days=2)
        record = self.record(
            5, day, cause="  heat wave ", cause_category="HEAT"
        )
        record.refresh_from_db()
        self.assertEqual(
            (record.batch, record.quantity, record.date, record.cause),
            (self.batch, 5, day, "heat wave"),
        )
        self.assertEqual(
            (record.cause_category, record.status, record.created_by, record.request_key),
            ("HEAT", "POSTED", self.manager, None),
        )
        movement = BirdMovement.objects.get(type="MORTALITY")
        self.assertEqual(
            (movement.quantity, movement.reference_id, movement.date),
            (-5, record.pk, day),
        )
        self.assertEqual(selectors.live_quantity(self.batch.pk), 995)
        self.assertEqual(selectors.available_quantity(self.batch.pk), 995)

    def test_defaults_to_today_and_unknown(self):
        record = self.record(1)
        self.assertEqual((record.date, record.cause, record.cause_category),
                         (self.today, None, "UNKNOWN"))

    def test_audits_the_record_and_the_movement(self):
        before = AuditLog.objects.count()
        record = self.record(5, cause="x")
        movement = BirdMovement.objects.get(type="MORTALITY")
        entries = list(AuditLog.objects.all()[: AuditLog.objects.count() - before])
        self.assertEqual(
            {(e.action, e.entity_type, e.entity_id) for e in entries},
            {
                ("CREATE", "MORTALITY", record.pk),
                ("CREATE", "BIRD_MOVEMENT", movement.pk),
            },
        )
        logged = next(e for e in entries if e.entity_type == "MORTALITY")
        self.assertEqual(
            logged.changed_values,
            {
                "batch_id": self.batch.pk,
                "quantity": 5,
                "date": self.today.isoformat(),
                "cause": "x",
                "cause_category": "UNKNOWN",
            },
        )

    def test_all_available_birds_may_die_but_not_more(self):
        self.assert_refused(Conflict, "insufficient_stock", self.record, 1001)
        self.record(1000)
        self.assertEqual(selectors.available_quantity(self.batch.pk), 0)
        self.assert_refused(Conflict, "insufficient_stock", self.record, 1)

    def test_bad_input(self):
        for code, field, kwargs in (
            ("out_of_range", "qty", {"qty": 0}),
            ("out_of_range", "qty", {"qty": -1}),
            ("out_of_range", "qty", {"qty": MAX_QTY + 1}),
            ("invalid_type", "qty", {"qty": True}),
            ("invalid_type", "qty", {"qty": 2.5}),
            ("invalid_choice", "cause_category", {"cause_category": "FLU"}),
            ("invalid_choice", "cause_category", {"cause_category": None}),
            ("too_long", "cause", {"cause": "a" * 501}),
            ("invalid_type", "cause", {"cause": 5}),
            ("date_in_future", "date", {"date": self.today + timedelta(days=1)}),
            ("date_too_old", "date", {"date": self.today - timedelta(days=8)}),
            ("date_too_early", "date", {"date": self.today - timedelta(days=6)}),
            ("invalid_type", "date", {"date": "2026-01-01"}),
            ("invalid_request_key", "request_key", {"request_key": "nope"}),
        ):
            with self.subTest(kwargs=kwargs):
                error = self.assert_refused(
                    ValidationFailed, code, lambda: self.record(**{"qty": 5, **kwargs})
                )
                self.assertEqual(error.field, field)

    def test_unknown_batch(self):
        self.assert_refused(NotFound, "not_found", self.record, batch_id=999999)

    def test_a_batch_that_has_not_started_has_no_birds_to_lose(self):
        planned = services.create_batch(
            self.product.pk,
            "B-002",
            50,
            self.today + timedelta(days=3),
            self.manager,
            status="PLANNED",
        )
        self.assert_refused(
            ValidationFailed, "date_too_early", self.record, batch_id=planned.pk
        )

    def test_works_on_a_batch_in_any_status(self):
        # Birds that exist must always be recordable (§2.4.3).
        batch = services.create_batch(
            self.product.pk, "B-003", 10, self.today, self.manager
        )
        services.change_batch_status(batch.pk, "CANCELLED", self.manager)
        self.record(1, batch_id=batch.pk)

    def test_same_request_key_returns_the_first_record(self):
        key = uuid.uuid4()
        first = self.record(5, request_key=key)
        before = self.counts()
        again = self.record(5, request_key=str(key))
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(self.counts(), before)
        self.assertEqual(selectors.live_quantity(self.batch.pk), 995)

    def test_a_failed_movement_leaves_nothing_behind(self):
        from unittest import mock

        with mock.patch.object(
            services, "post_bird_movement", side_effect=RuntimeError("boom")
        ):
            self.assert_refused(RuntimeError, None, self.record)


class VoidMortalityTests(MortalityTestCase):
    def test_puts_the_birds_back_and_marks_the_record(self):
        record = self.record(50)
        self.assertEqual(selectors.live_quantity(self.batch.pk), 950)
        result = services.void_mortality(record.pk, "  typed 50 not 5 ", self.manager)
        record.refresh_from_db()
        self.assertEqual((result.pk, record.status), (record.pk, "VOIDED"))
        self.assertEqual(
            (record.voided_by, record.void_reason), (self.manager, "typed 50 not 5")
        )
        self.assertIsNotNone(record.voided_at)
        reversal = BirdMovement.objects.get(type="MORTALITY_REVERSAL")
        self.assertEqual(
            (reversal.quantity, reversal.reference_id, reversal.date),
            (50, record.pk, self.today),
        )
        self.assertEqual(selectors.live_quantity(self.batch.pk), 1000)
        self.assertEqual(selectors.available_quantity(self.batch.pk), 1000)
        # The original movement stays in the ledger.
        self.assertEqual(BirdMovement.objects.filter(type="MORTALITY").count(), 1)

    def test_a_backdated_mortality_is_reversed_with_todays_date(self):
        record = self.record(5, self.today - timedelta(days=3))
        services.void_mortality(record.pk, "mistake", self.manager)
        self.assertEqual(BirdMovement.objects.get(type="MORTALITY_REVERSAL").date, self.today)

    def test_audits_the_void(self):
        record = self.record(5)
        services.void_mortality(record.pk, "mistake", self.manager)
        entry = AuditLog.objects.filter(entity_type="MORTALITY", action="VOID").get()
        self.assertEqual(entry.entity_id, record.pk)
        self.assertEqual(
            entry.changed_values,
            {"status": {"from": "POSTED", "to": "VOIDED"}, "void_reason": "mistake"},
        )
        # The reversal movement is audited too.
        self.assertEqual(
            AuditLog.objects.filter(
                entity_type="BIRD_MOVEMENT", action="CREATE"
            ).count(),
            3,  # INITIAL, MORTALITY, MORTALITY_REVERSAL
        )

    def test_a_record_is_voided_only_once(self):
        record = self.record(5)
        services.void_mortality(record.pk, "mistake", self.manager)
        self.assert_refused(
            Conflict, "already_voided", services.void_mortality, record.pk, "again", self.manager
        )

    def test_bad_input(self):
        record = self.record(5)
        for reason in (None, "", "  ", "ab", "a" * 501, 5):
            with self.subTest(reason=reason):
                self.assert_refused(
                    ValidationFailed, None, services.void_mortality, record.pk, reason, self.manager
                )
        self.assert_refused(
            NotFound, "not_found", services.void_mortality, 999999, "mistake", self.manager
        )

    def test_a_voided_mortality_can_be_recorded_again_correctly(self):
        record = self.record(50)
        services.void_mortality(record.pk, "mistake", self.manager)
        self.record(5)
        self.assertEqual(selectors.live_quantity(self.batch.pk), 995)


class AdjustStockTests(MortalityTestCase):
    def adjust(self, qty, reason="recount", **kwargs):
        return services.adjust_stock(
            kwargs.pop("batch_id", self.batch.pk), qty, reason, self.manager, **kwargs
        )

    def test_positive_and_negative_adjustments(self):
        day = self.today - timedelta(days=1)
        up = self.adjust(7, " found 7 more ", date=day)
        down = self.adjust(-10)
        up.refresh_from_db()
        self.assertEqual(
            (up.type, up.quantity, up.reference_id, up.date, up.notes, up.created_by),
            ("ADJUSTMENT", 7, None, day, "found 7 more", self.manager),
        )
        self.assertEqual((down.quantity, down.date), (-10, self.today))
        self.assertEqual(selectors.live_quantity(self.batch.pk), 997)

    def test_audited_as_a_movement(self):
        movement = self.adjust(3)
        entry = AuditLog.objects.first()
        self.assertEqual(
            (entry.action, entry.entity_type, entry.entity_id),
            ("CREATE", "BIRD_MOVEMENT", movement.pk),
        )
        self.assertEqual(entry.changed_values["notes"], "recount")

    def test_may_empty_the_batch_but_not_go_below_zero(self):
        self.assert_refused(Conflict, "insufficient_stock", self.adjust, -1001)
        self.adjust(-1000)
        self.assertEqual(selectors.available_quantity(self.batch.pk), 0)
        self.assert_refused(Conflict, "insufficient_stock", self.adjust, -1)

    def test_bad_input(self):
        for code, field, kwargs in (
            ("out_of_range", "signed_qty", {"qty": 0}),
            ("out_of_range", "signed_qty", {"qty": MAX_QTY + 1}),
            ("out_of_range", "signed_qty", {"qty": -MAX_QTY - 1}),
            ("invalid_type", "signed_qty", {"qty": True}),
            ("required", "reason", {"reason": " "}),
            ("too_short", "reason", {"reason": "ab"}),
            ("too_long", "reason", {"reason": "a" * 501}),
            ("date_in_future", "date", {"date": self.today + timedelta(days=1)}),
            ("date_too_old", "date", {"date": self.today - timedelta(days=8)}),
            ("date_too_early", "date", {"date": self.today - timedelta(days=6)}),
            ("invalid_request_key", "request_key", {"request_key": "nope"}),
        ):
            with self.subTest(kwargs=kwargs):
                error = self.assert_refused(
                    ValidationFailed, code, lambda: self.adjust(**{"qty": 1, **kwargs})
                )
                self.assertEqual(error.field, field)

    def test_unknown_batch(self):
        self.assert_refused(NotFound, "not_found", self.adjust, 1, batch_id=999999)

    def test_same_request_key_returns_the_first_movement(self):
        key = uuid.uuid4()
        first = self.adjust(4, request_key=key)
        before = self.counts()
        again = self.adjust(4, request_key=str(key))
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(self.counts(), before)
        self.assertEqual(selectors.live_quantity(self.batch.pk), 1004)


class DatabaseTests(MortalityTestCase):
    def test_database_rules(self):
        record = self.record(5)
        for fields in (
            {"quantity": 0},
            {"quantity": MAX_QTY + 1},
            {"status": "VOIDED"},  # a void needs all three void fields
        ):
            with self.subTest(fields=fields):
                row = {
                    "batch": self.batch,
                    "quantity": 1,
                    "date": self.today,
                    "created_by": self.manager,
                    **fields,
                }
                with self.assertRaises(IntegrityError), transaction.atomic():
                    MortalityRecord.objects.create(**row)
        self.assertEqual(record.status, "POSTED")

    def test_a_record_can_change_only_through_its_void_service(self):
        record = self.record(5)
        record.cause = "changed"
        for action in (
            record.save,
            record.delete,
            lambda: MortalityRecord.objects.update(cause="x"),
            lambda: MortalityRecord.objects.filter(pk=record.pk).delete(),
        ):
            with self.assertRaises(ImmutableRowError):
                action()

    def test_one_movement_per_record(self):
        record = self.record(5)
        with self.assertRaises(IntegrityError), transaction.atomic():
            BirdMovement.objects.create(
                batch=self.batch,
                quantity=-5,
                type="MORTALITY",
                reference_id=record.pk,
                date=self.today,
                created_by=self.manager,
            )

    def test_admin_pages_are_read_only(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        boss = get_user_model().objects.create_superuser(
            "root", "root@example.com", "pw-123456789"
        )
        self.client.force_login(boss)
        self.assertEqual(
            self.client.get(reverse("admin:farm_mortalityrecord_add")).status_code, 403
        )
