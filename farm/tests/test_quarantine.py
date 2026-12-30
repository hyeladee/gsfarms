import uuid
from datetime import timedelta
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from common.models import ImmutableRowError
from common.validators import MAX_QTY
from farm import selectors, services
from farm.models import BirdMovement, MortalityRecord, QuarantineEvent
from farm.tests.testing import FarmTestCase, make_user
from users import roles
from users.services import may_view


class QuarantineTestCase(FarmTestCase):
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

    def start(self, qty=20, reason="sick birds", date=None, **kwargs):
        return services.quarantine_stock(
            kwargs.pop("batch_id", self.batch.pk), qty, reason, self.manager, date, **kwargs
        )

    def release(self, start, qty=5, **kwargs):
        return services.release_quarantine(start.pk, qty, self.manager, **kwargs)

    def die(self, qty=2, date=None, **kwargs):
        return services.record_mortality(
            kwargs.pop("batch_id", self.batch.pk), qty, date, self.manager, **kwargs
        )

    def figures(self):
        pk = self.batch.pk
        return (
            selectors.live_quantity(pk),
            selectors.quarantined_quantity(pk),
            selectors.available_quantity(pk),
        )

    def counts(self):
        return (
            QuarantineEvent.objects.count(),
            MortalityRecord.objects.count(),
            BirdMovement.objects.count(),
            AuditLog.objects.count(),
        )

    def assert_refused(self, error, code, call, *args, **kwargs):
        before, figures = self.counts(), self.figures()
        with self.assertRaises(error) as caught:
            call(*args, **kwargs)
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.figures(), figures)
        return caught.exception


class PermissionTests(QuarantineTestCase):
    def test_who_may_start_release_and_view(self):
        can_start = {roles.ADMIN, roles.FARM_MANAGER, roles.FARM_STAFF}
        can_release = {roles.ADMIN, roles.FARM_MANAGER}
        can_view = {roles.ADMIN, roles.FARM_MANAGER, roles.FARM_STAFF, roles.VIEWER}
        incident = self.start(100)
        for number, role in enumerate(roles.ROLE_PERMISSIONS):
            with self.subTest(role=role):
                user = make_user(f"user{number}", role)
                calls = {
                    "start": (
                        lambda: services.quarantine_stock(
                            self.batch.pk, 1, "sick", user
                        ),
                        can_start,
                    ),
                    "release": (
                        lambda: services.release_quarantine(incident.pk, 1, user),
                        can_release,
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
                self.assertEqual(may_view(user, QuarantineEvent), role in can_view)


class SelectorTests(QuarantineTestCase):
    def test_figures_follow_the_events(self):
        self.assertEqual(self.figures(), (1000, 0, 1000))
        first = self.start(20)
        second = self.start(10)
        self.assertEqual(self.figures(), (1000, 30, 970))
        self.release(first, 6)
        self.assertEqual(self.figures(), (1000, 24, 976))
        self.assertEqual(selectors.quarantine_remaining(first.pk), 14)
        self.assertEqual(selectors.quarantine_remaining(second.pk), 10)

    def test_remaining_is_zero_for_anything_but_a_start(self):
        start = self.start(10)
        release = self.release(start, 4)
        self.assertEqual(selectors.quarantine_remaining(release.pk), 0)
        self.assertEqual(selectors.quarantine_remaining(999999), 0)

    def test_quarantine_is_counted_per_batch(self):
        other = services.create_batch(
            self.product.pk, "B-002", 50, self.today, self.manager
        )
        self.start(20)
        self.assertEqual(selectors.quarantined_quantity(other.pk), 0)


class StartQuarantineTests(QuarantineTestCase):
    def test_saves_the_event_and_moves_no_bird(self):
        day = self.today - timedelta(days=2)
        event = self.start(20, " sick birds ", day)
        event.refresh_from_db()
        self.assertEqual(
            (event.batch, event.type, event.quantity, event.origin, event.date),
            (self.batch, "START", 20, None, day),
        )
        self.assertEqual(
            (event.reason, event.reference_id, event.created_by, event.request_key),
            ("sick birds", None, self.manager, None),
        )
        self.assertEqual(self.figures(), (1000, 20, 980))
        self.assertEqual(BirdMovement.objects.count(), 1)  # only the PLACEMENT

    def test_defaults_to_today(self):
        self.assertEqual(self.start().date, self.today)

    def test_audit_entry(self):
        before = AuditLog.objects.count()
        event = self.start(20)
        self.assertEqual(AuditLog.objects.count(), before + 1)
        entry = AuditLog.objects.first()
        self.assertEqual(
            (entry.action, entry.entity_type, entry.entity_id),
            ("CREATE", "QUARANTINE_EVENT", event.pk),
        )
        self.assertEqual(
            entry.changed_values,
            {
                "batch_id": self.batch.pk,
                "type": "START",
                "quantity": 20,
                "origin_id": None,
                "date": self.today.isoformat(),
                "reason": "sick birds",
                "reference_id": None,
            },
        )

    def test_all_available_birds_may_be_quarantined_but_not_more(self):
        self.assert_refused(Conflict, "insufficient_stock", self.start, 1001)
        self.start(1000)
        self.assertEqual(self.figures(), (1000, 1000, 0))
        self.assert_refused(Conflict, "insufficient_stock", self.start, 1)

    def test_bad_input(self):
        for code, field, kwargs in (
            ("out_of_range", "qty", {"qty": 0}),
            ("out_of_range", "qty", {"qty": MAX_QTY + 1}),
            ("invalid_type", "qty", {"qty": True}),
            ("required", "reason", {"reason": "  "}),
            ("too_short", "reason", {"reason": "ab"}),
            ("too_long", "reason", {"reason": "a" * 501}),
            ("date_in_future", "date", {"date": self.today + timedelta(days=1)}),
            ("date_too_old", "date", {"date": self.today - timedelta(days=8)}),
            ("date_too_early", "date", {"date": self.today - timedelta(days=6)}),
            ("invalid_request_key", "request_key", {"request_key": "nope"}),
        ):
            with self.subTest(kwargs=kwargs):
                error = self.assert_refused(
                    ValidationFailed, code, lambda: self.start(**kwargs)
                )
                self.assertEqual(error.field, field)

    def test_unknown_batch(self):
        self.assert_refused(NotFound, "not_found", self.start, batch_id=999999)

    def test_same_request_key_returns_the_first_event(self):
        key = uuid.uuid4()
        first = self.start(request_key=key)
        before = self.counts()
        again = self.start(request_key=str(key))
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(self.counts(), before)

    def test_internal_start_takes_a_reference_for_returned_birds(self):
        with transaction.atomic():
            event = services.start_quarantine(
                self.batch.pk, 5, "Returned: sale S-1", 77, None, self.manager
            )
        self.assertEqual(event.reference_id, 77)
        with self.assertRaises(ValidationFailed) as caught, transaction.atomic():
            services.start_quarantine(
                self.batch.pk, 5, "Returned", 0, None, self.manager
            )
        self.assertEqual(caught.exception.field, "reference_id")


class ReleaseTests(QuarantineTestCase):
    def test_release_returns_birds_to_sellable_stock(self):
        start = self.start(20, date=self.today - timedelta(days=2))
        event = self.release(start, 6, date=self.today - timedelta(days=1))
        event.refresh_from_db()
        self.assertEqual(
            (event.type, event.quantity, event.origin, event.batch, event.reference_id),
            ("RELEASE", 6, start, self.batch, None),
        )
        self.assertEqual(event.date, self.today - timedelta(days=1))
        self.assertEqual(self.figures(), (1000, 14, 986))
        self.assertEqual(BirdMovement.objects.count(), 1)

    def test_partial_releases_until_nothing_is_left(self):
        start = self.start(10)
        self.release(start, 4)
        self.release(start, 6)
        self.assertEqual(selectors.quarantine_remaining(start.pk), 0)
        self.assert_refused(Conflict, "insufficient_quarantine", self.release, start, 1)

    def test_cannot_release_more_than_remains(self):
        start = self.start(10)
        self.assert_refused(Conflict, "insufficient_quarantine", self.release, start, 11)

    def test_audit_entry(self):
        start = self.start(10)
        event = self.release(start, 4)
        entry = AuditLog.objects.first()
        self.assertEqual(
            (entry.action, entry.entity_type, entry.entity_id),
            ("CREATE", "QUARANTINE_EVENT", event.pk),
        )
        self.assertEqual(entry.changed_values["origin_id"], start.pk)

    def test_bad_input(self):
        start = self.start(10, date=self.today - timedelta(days=2))
        for code, field, kwargs in (
            ("out_of_range", "qty", {"qty": 0}),
            ("invalid_type", "qty", {"qty": 1.5}),
            ("date_in_future", "date", {"date": self.today + timedelta(days=1)}),
            ("date_too_early", "date", {"date": self.today - timedelta(days=3)}),
            ("invalid_request_key", "request_key", {"request_key": "nope"}),
        ):
            with self.subTest(kwargs=kwargs):
                error = self.assert_refused(
                    ValidationFailed, code, lambda: self.release(start, **{"qty": 1, **kwargs})
                )
                self.assertEqual(error.field, field)

    def test_only_a_start_can_be_released(self):
        start = self.start(10)
        release = self.release(start, 2)
        error = self.assert_refused(
            ValidationFailed, "not_a_quarantine_start", self.release, release, 1
        )
        self.assertEqual(error.field, "start_event_id")
        self.assert_refused(
            NotFound, "not_found", services.release_quarantine, 999999, 1, self.manager
        )

    def test_same_request_key_returns_the_first_event(self):
        start = self.start(10)
        key = uuid.uuid4()
        first = self.release(start, 3, request_key=key)
        before = self.counts()
        again = self.release(start, 3, request_key=str(key))
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(self.counts(), before)


class VoidQuarantineTests(QuarantineTestCase):
    def void(self, start, reference=11):
        with transaction.atomic():
            return services.void_quarantine(start.pk, reference, self.manager)

    def test_voids_a_whole_untouched_incident(self):
        start = self.start(20)
        event = self.void(start)
        self.assertEqual(
            (event.type, event.quantity, event.origin, event.batch, event.reference_id, event.date),
            ("VOID", 20, start, self.batch, 11, self.today),
        )
        self.assertEqual(self.figures(), (1000, 0, 1000))
        entry = AuditLog.objects.first()
        self.assertEqual(
            (entry.action, entry.entity_type, entry.entity_id),
            ("CREATE", "QUARANTINE_EVENT", event.pk),
        )

    def test_refused_once_anything_has_left(self):
        released = self.start(20)
        self.release(released, 1)
        died = self.start(20)
        self.die(1, from_quarantine_id=died.pk)
        for start in (released, died):
            before = self.counts()
            with self.assertRaises(Conflict) as caught, transaction.atomic():
                services.void_quarantine(start.pk, 11, self.manager)
            self.assertEqual(caught.exception.code, "quarantine_touched")
            self.assertEqual(self.counts(), before)

    def test_cannot_be_voided_twice(self):
        start = self.start(20)
        self.void(start)
        with self.assertRaises(Conflict), transaction.atomic():
            services.void_quarantine(start.pk, 12, self.manager)

    def test_bad_input(self):
        start = self.start(20)
        release = self.release(start, 1)
        for args, error in (
            ((start.pk, None), ValidationFailed),
            ((start.pk, 0), ValidationFailed),
            ((release.pk, 11), ValidationFailed),
            ((999999, 11), NotFound),
        ):
            with self.subTest(args=args):
                with self.assertRaises(error), transaction.atomic():
                    services.void_quarantine(*args, self.manager)


class MortalityFromQuarantineTests(QuarantineTestCase):
    def test_deaths_come_out_of_the_incident_not_the_available_stock(self):
        start = self.start(20)
        record = self.die(4, from_quarantine_id=start.pk, cause_category="DISEASE")
        self.assertEqual(self.figures(), (996, 16, 980))
        died = QuarantineEvent.objects.get(type="DIED")
        self.assertEqual(
            (died.origin, died.batch, died.quantity, died.reference_id, died.date),
            (start, self.batch, 4, record.pk, record.date),
        )
        movement = BirdMovement.objects.get(type="MORTALITY")
        self.assertEqual((movement.quantity, movement.reference_id), (-4, record.pk))
        self.assertEqual(selectors.quarantine_remaining(start.pk), 16)

    def test_audit_entries(self):
        start = self.start(20)
        before = AuditLog.objects.count()
        record = self.die(4, from_quarantine_id=start.pk)
        entries = list(AuditLog.objects.all()[: AuditLog.objects.count() - before])
        self.assertEqual(
            {(e.action, e.entity_type) for e in entries},
            {
                ("CREATE", "MORTALITY"),
                ("CREATE", "QUARANTINE_EVENT"),
                ("CREATE", "BIRD_MOVEMENT"),
            },
        )
        logged = next(e for e in entries if e.entity_type == "MORTALITY")
        self.assertEqual(logged.entity_id, record.pk)
        self.assertEqual(logged.changed_values["from_quarantine_id"], start.pk)

    def test_all_birds_of_an_incident_may_die_but_not_more(self):
        start = self.start(5)
        self.assert_refused(
            Conflict, "insufficient_quarantine", self.die, 6, from_quarantine_id=start.pk
        )
        self.die(5, from_quarantine_id=start.pk)
        self.assertEqual(self.figures(), (995, 0, 995))

    def test_quarantined_birds_are_not_available_for_a_normal_mortality(self):
        self.start(995)
        self.assert_refused(Conflict, "insufficient_stock", self.die, 6)
        self.die(5)

    def test_an_incident_of_another_batch_is_refused(self):
        other = services.create_batch(
            self.product.pk, "B-002", 100, self.today, self.manager
        )
        elsewhere = self.start(10, batch_id=other.pk)
        error = self.assert_refused(
            ValidationFailed, "invalid_quarantine", self.die, 1, from_quarantine_id=elsewhere.pk
        )
        self.assertEqual(error.field, "from_quarantine_id")

    def test_only_a_start_may_be_named(self):
        start = self.start(10)
        release = self.release(start, 1)
        self.assert_refused(
            ValidationFailed, "not_a_quarantine_start", self.die, 1, from_quarantine_id=release.pk
        )
        self.assert_refused(NotFound, "not_found", self.die, 1, from_quarantine_id=999999)

    def test_a_death_cannot_be_dated_before_its_quarantine_began(self):
        began = self.today - timedelta(days=2)
        start = self.start(20, date=began)
        error = self.assert_refused(
            ValidationFailed,
            "date_too_early",
            self.die,
            4,
            from_quarantine_id=start.pk,
            date=began - timedelta(days=1),
        )
        self.assertEqual(error.field, "date")
        # The same day is allowed, and so is a later one.
        record = services.record_mortality(
            self.batch.pk, 4, began, self.manager, from_quarantine_id=start.pk
        )
        self.assertEqual(record.date, began)
        # A normal mortality is not affected by the quarantine.
        services.record_mortality(
            self.batch.pk, 1, began - timedelta(days=1), self.manager
        )

    def test_a_failure_rolls_everything_back(self):
        start = self.start(20)
        with mock.patch.object(
            services, "post_bird_movement", side_effect=RuntimeError("boom")
        ):
            self.assert_refused(
                RuntimeError, None, self.die, 4, from_quarantine_id=start.pk
            )

    def test_same_request_key_returns_the_first_record(self):
        start = self.start(20)
        key = uuid.uuid4()
        first = self.die(4, from_quarantine_id=start.pk, request_key=key)
        before = self.counts()
        again = self.die(4, from_quarantine_id=start.pk, request_key=str(key))
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(self.counts(), before)

    def test_a_mortality_from_quarantine_can_be_voided(self):
        start = self.start(20)
        record = self.die(4, from_quarantine_id=start.pk)
        self.assertEqual(self.figures(), (996, 16, 980))
        services.void_mortality(record.pk, "mistake", self.manager)
        # The birds are back, in the same quarantine.
        self.assertEqual(self.figures(), (1000, 20, 980))
        self.assertEqual(selectors.quarantine_remaining(start.pk), 20)
        event = QuarantineEvent.objects.get(type="DIED_REVERSAL")
        self.assertEqual(
            (event.origin_id, event.reference_id, event.quantity, event.batch_id),
            (start.pk, record.pk, 4, self.batch.pk),
        )
        entry = AuditLog.objects.filter(
            entity_type="QUARANTINE_EVENT", entity_id=event.pk, action="CREATE"
        )
        self.assertTrue(entry.exists())

    def test_a_voided_death_is_not_counted_as_died_in_quarantine(self):
        start = self.start(20)
        record = self.die(4, from_quarantine_id=start.pk)
        self.die(2, from_quarantine_id=start.pk)
        services.void_mortality(record.pk, "mistake", self.manager)
        totals = selectors.quarantine_totals(self.batch.pk)
        self.assertEqual(totals.total_died_in_quarantine, 2)
        self.assertEqual(selectors.quarantine_remaining(start.pk), 18)

    def test_birds_of_a_voided_death_can_be_released_or_die_again(self):
        start = self.start(20)
        record = self.die(20, from_quarantine_id=start.pk)
        self.assertEqual(selectors.quarantine_remaining(start.pk), 0)
        services.void_mortality(record.pk, "mistake", self.manager)
        self.assertEqual(selectors.quarantine_remaining(start.pk), 20)
        self.die(5, from_quarantine_id=start.pk)
        self.assertEqual(selectors.quarantine_remaining(start.pk), 15)

    def test_a_death_from_quarantine_is_voided_once(self):
        start = self.start(20)
        record = self.die(4, from_quarantine_id=start.pk)
        services.void_mortality(record.pk, "mistake", self.manager)
        self.assert_refused(
            Conflict, "already_voided", services.void_mortality, record.pk, "again", self.manager
        )
        self.assertEqual(QuarantineEvent.objects.filter(type="DIED_REVERSAL").count(), 1)

    def test_the_voided_death_is_clean_for_the_integrity_check(self):
        start = self.start(20)
        record = self.die(4, from_quarantine_id=start.pk)
        services.void_mortality(record.pk, "mistake", self.manager)
        self.assertEqual(
            [p for p in selectors.integrity_problems() if p.check.startswith("quarantine.")], []
        )

    def test_the_integrity_check_sees_a_voided_death_without_its_reversal(self):
        start = self.start(20)
        record = self.die(4, from_quarantine_id=start.pk)
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE farm_mortalityrecord SET status='VOIDED', voided_by_id=%s, "
                "voided_at=now(), void_reason='x' WHERE id=%s",
                [self.manager.pk, record.pk],
            )
        codes = {p.check for p in selectors.integrity_problems()}
        self.assertIn("quarantine.died_without_mortality", codes)

    def test_a_normal_mortality_can_still_be_voided(self):
        normal = self.die(3)
        services.void_mortality(normal.pk, "mistake", self.manager)
        self.assertEqual(QuarantineEvent.objects.filter(type="DIED_REVERSAL").count(), 0)


class BatchStatusTests(QuarantineTestCase):
    def test_a_batch_with_birds_in_quarantine_cannot_be_completed(self):
        batch = services.create_batch(
            self.product.pk, "B-009", 10, self.today, self.manager
        )
        services.quarantine_stock(batch.pk, 10, "sick birds", self.manager)
        # Nothing is available, but the birds are still in quarantine.
        self.assertEqual(selectors.available_quantity(batch.pk), 0)
        self.assert_refused(
            Conflict,
            "stock_left",
            services.change_batch_status,
            batch.pk,
            "COMPLETED",
            self.manager,
        )

    def test_a_batch_can_be_completed_once_its_quarantine_is_empty(self):
        batch = services.create_batch(
            self.product.pk, "B-010", 10, self.today, self.manager
        )
        start = services.quarantine_stock(batch.pk, 10, "sick birds", self.manager)
        services.record_mortality(
            batch.pk, 10, None, self.manager, from_quarantine_id=start.pk
        )
        services.change_batch_status(batch.pk, "COMPLETED", self.manager)


class DatabaseTests(QuarantineTestCase):
    def make(self, **fields):
        row = {
            "batch": self.batch,
            "type": "START",
            "quantity": 1,
            "date": self.today,
            "created_by": self.manager,
            **fields,
        }
        with self.assertRaises(IntegrityError), transaction.atomic():
            QuarantineEvent.objects.create(**row)

    def test_database_rules(self):
        start = self.start(10)
        self.make(quantity=0)
        self.make(quantity=MAX_QTY + 1)
        self.make(type="START", origin=start)  # a START has no origin
        self.make(type="RELEASE")  # anything else needs one
        self.make(type="RELEASE", origin=start, reference_id=5)
        self.make(type="DIED", origin=start)  # needs its mortality record
        self.make(type="VOID", origin=start)  # needs its return item

    def test_one_void_per_start_and_one_died_per_mortality(self):
        start = self.start(10)
        QuarantineEvent.objects.create(
            batch=self.batch, type="VOID", quantity=10, origin=start,
            reference_id=1, date=self.today, created_by=self.manager,
        )
        self.make(type="VOID", origin=start, reference_id=2)
        other = self.start(10)
        QuarantineEvent.objects.create(
            batch=self.batch, type="DIED", quantity=1, origin=other,
            reference_id=9, date=self.today, created_by=self.manager,
        )
        self.make(type="DIED", origin=other, reference_id=9)

    def test_ledger_rows_cannot_change_or_be_deleted(self):
        event = self.start(10)
        event.notes = "changed"
        for action in (
            event.save,
            event.delete,
            lambda: QuarantineEvent.objects.update(notes="x"),
            lambda: QuarantineEvent.objects.filter(pk=event.pk).delete(),
            lambda: QuarantineEvent.objects.bulk_update([event], ["notes"]),
        ):
            with self.assertRaises(ImmutableRowError):
                action()

    def test_admin_page_is_read_only(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        boss = get_user_model().objects.create_superuser(
            "root", "root@example.com", "pw-123456789"
        )
        self.client.force_login(boss)
        self.assertEqual(
            self.client.get(reverse("admin:farm_quarantineevent_add")).status_code, 403
        )


class OutsideTransactionTests(TransactionTestCase):
    """Internal functions refuse to run outside a transaction (§2.4.5)."""

    def test_refused_outside_a_transaction(self):
        from io import StringIO

        from django.core.management import call_command

        call_command("setup_roles", stdout=StringIO())
        manager = make_user("manager", roles.FARM_MANAGER)
        product = services.create_product("Broiler", manager)
        batch = services.create_batch(product.pk, "B-001", 10, today(), manager)
        with self.assertRaises(RuntimeError):
            services.start_quarantine(batch.pk, 1, "sick", None, None, manager)
        with self.assertRaises(RuntimeError):
            services.void_quarantine(1, 1, manager)
