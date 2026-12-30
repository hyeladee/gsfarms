import datetime
from datetime import timedelta
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.urls import reverse

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from farm import services
from farm.models import Batch, BirdMovement
from farm.selectors import available_quantity, live_quantity
from farm.tests.testing import FarmTestCase, User, make_user
from users import roles
from users.services import may_view

ALLOWED_CHANGES = [
    ("PLANNED", "ACTIVE"),
    ("PLANNED", "CANCELLED"),
    ("ACTIVE", "COMPLETED"),
    ("ACTIVE", "CANCELLED"),
]
STATUSES = ["PLANNED", "ACTIVE", "COMPLETED", "CANCELLED"]


class BatchTestCase(FarmTestCase):
    def setUp(self):
        super().setUp()
        self.product = services.create_product("Broiler", self.manager, sku="BR-01")
        self.today = today()
        self.count = 0

    def create(self, code=None, qty="auto", start=None, **kwargs):
        if code is None:
            self.count += 1
            code = f"B-{self.count:03d}"
        start = self.today - timedelta(days=3) if start is None else start
        if qty == "auto":
            # A batch that has not started cannot hold birds yet.
            later = type(start) is datetime.date and start > self.today
            qty = None if later else 1000
        return services.create_batch(
            self.product.pk, code, qty, start, self.manager, **kwargs
        )

    def empty(self, batch):
        """Take every bird out with a stock adjustment."""
        services.post_bird_movement(
            batch.pk,
            -live_quantity(batch.pk),
            "ADJUSTMENT",
            None,
            self.today,
            self.manager,
        )

    def batch_in(self, status):
        """A batch that has reached the given status by allowed changes."""
        batch = self.create(status="PLANNED" if status == "PLANNED" else "ACTIVE")
        if status in ("COMPLETED", "CANCELLED"):
            if status == "COMPLETED":
                self.empty(batch)
            services.change_batch_status(batch.pk, status, self.manager)
        return Batch.objects.get(pk=batch.pk)

    def counts(self):
        return (
            Batch.objects.count(),
            BirdMovement.objects.count(),
            AuditLog.objects.count(),
        )

    def assert_refused(self, error, code, call, *args, **kwargs):
        before = self.counts()
        statuses = list(Batch.objects.order_by("pk").values_list("status", flat=True))
        with self.assertRaises(error) as caught:
            call(*args, **kwargs)
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.counts(), before)
        self.assertEqual(
            list(Batch.objects.order_by("pk").values_list("status", flat=True)),
            statuses,
        )
        return caught.exception


class PermissionTests(BatchTestCase):
    def test_only_admin_and_farm_manager_may_write(self):
        allowed = {roles.ADMIN, roles.FARM_MANAGER}
        existing = self.create(status="PLANNED")
        for number, role in enumerate(roles.ROLE_PERMISSIONS):
            with self.subTest(role=role):
                user = make_user(f"user{number}", role)
                args = (self.product.pk, f"R-{number}", 10, self.today, user)
                if role in allowed:
                    batch = services.create_batch(*args)
                    services.change_batch_status(batch.pk, "CANCELLED", user)
                    continue
                with self.assertLogs("users.services", "WARNING"):
                    self.assert_refused(
                        PermissionDenied, None, services.create_batch, *args
                    )
                    self.assert_refused(
                        PermissionDenied,
                        None,
                        services.change_batch_status,
                        existing.pk,
                        "ACTIVE",
                        user,
                    )

    def test_who_may_view_batches_and_movements(self):
        see_movements = {
            roles.ADMIN,
            roles.FARM_MANAGER,
            roles.FARM_STAFF,
            roles.VIEWER,
        }
        for number, role in enumerate(roles.ROLE_PERMISSIONS):
            with self.subTest(role=role):
                user = make_user(f"viewer{number}", role)
                self.assertTrue(may_view(user, Batch))
                self.assertEqual(
                    may_view(user, BirdMovement), role in see_movements
                )


class CreateBatchTests(BatchTestCase):
    def test_saves_the_batch_and_its_first_placement(self):
        start = self.today - timedelta(days=3)
        batch = self.create(" br-7 ", 1000, start, notes=" first lot ")
        batch.refresh_from_db()
        self.assertEqual(
            (batch.code, batch.product, batch.start_date, batch.expected_quantity),
            ("BR-7", self.product, start, None),
        )
        self.assertEqual((batch.status, batch.notes), ("ACTIVE", "first lot"))
        movement = BirdMovement.objects.get()
        self.assertEqual(
            (movement.batch, movement.quantity, movement.type, movement.reference_id),
            (batch, 1000, "PLACEMENT", None),
        )
        self.assertEqual((movement.date, movement.created_by), (start, self.manager))
        self.assertIsNone(movement.request_key)
        self.assertEqual(live_quantity(batch.pk), 1000)
        self.assertEqual(available_quantity(batch.pk), 1000)

    def test_audits_the_batch_and_the_movement(self):
        before = AuditLog.objects.count()
        batch = self.create("b-7")
        movement = BirdMovement.objects.get()
        entries = list(AuditLog.objects.all()[: AuditLog.objects.count() - before])
        self.assertEqual(
            {(e.action, e.entity_type, e.entity_id, e.user) for e in entries},
            {
                ("CREATE", "BATCH", batch.pk, self.manager),
                ("CREATE", "BIRD_MOVEMENT", movement.pk, self.manager),
            },
        )
        logged = next(e for e in entries if e.entity_type == "BATCH")
        self.assertEqual(
            logged.changed_values,
            {
                "product_id": self.product.pk,
                "code": "B-7",
                "initial_quantity": 1000,
                "expected_quantity": None,
                "start_date": batch.start_date.isoformat(),
                "status": "ACTIVE",
                "notes": "",
            },
        )

    def test_a_planned_batch_may_start_later_and_holds_no_birds(self):
        batch = self.create(start=self.today + timedelta(days=10), status="PLANNED")
        self.assertEqual(batch.status, "PLANNED")
        self.assertEqual(live_quantity(batch.pk), 0)
        self.assertEqual(BirdMovement.objects.count(), 0)

    def test_a_batch_may_be_made_with_no_birds_and_an_expected_number(self):
        batch = self.create(qty=None, expected_quantity=800)
        self.assertEqual(batch.expected_quantity, 800)
        self.assertEqual(live_quantity(batch.pk), 0)
        self.assertEqual(BirdMovement.objects.count(), 0)

    def test_birds_cannot_be_placed_in_a_batch_that_has_not_started(self):
        self.assert_refused(
            Conflict,
            "batch_not_started",
            self.create,
            qty=500,
            start=self.today + timedelta(days=10),
            status="PLANNED",
        )
        self.assertEqual(Batch.objects.count(), 0)

    def test_an_active_batch_cannot_start_later(self):
        error = self.assert_refused(
            ValidationFailed,
            "start_in_future",
            self.create,
            start=self.today + timedelta(days=1),
        )
        self.assertEqual(error.field, "start_date")

    def test_a_start_date_far_in_the_past_is_allowed(self):
        batch = self.create(start=self.today - timedelta(days=400))
        self.assertEqual(live_quantity(batch.pk), 1000)

    def test_bad_input(self):
        for code, field, kwargs in (
            ("required", "code", {"code": "  "}),
            ("invalid_code", "code", {"code": "B 1"}),
            ("invalid_code", "code", {"code": "B/1"}),
            ("too_long", "code", {"code": "A" * 41}),
            ("out_of_range", "initial_qty", {"qty": 0}),
            ("out_of_range", "initial_qty", {"qty": 1_000_001}),
            ("invalid_type", "initial_qty", {"qty": True}),
            ("invalid_type", "initial_qty", {"qty": 10.5}),
            ("invalid_choice", "status", {"status": "COMPLETED"}),
            ("invalid_choice", "status", {"status": "CANCELLED"}),
            ("invalid_choice", "status", {"status": None}),
            ("invalid_type", "start_date", {"start": "2026-01-01"}),
            ("invalid_type", "start_date", {"start": datetime.datetime.now()}),
            ("too_long", "notes", {"notes": "a" * 2001}),
        ):
            with self.subTest(kwargs=kwargs):
                args = {"code": "OK-1", **kwargs}
                error = self.assert_refused(
                    ValidationFailed, code, lambda: self.create(**args)
                )
                self.assertEqual(error.field, field)

    def test_start_date_none_is_refused(self):
        self.assert_refused(
            ValidationFailed,
            "invalid_type",
            services.create_batch,
            self.product.pk,
            "B-1",
            10,
            None,
            self.manager,
        )

    def test_unknown_and_inactive_products(self):
        self.assert_refused(
            NotFound,
            "not_found",
            services.create_batch,
            999999,
            "B-1",
            10,
            self.today,
            self.manager,
        )
        services.update_product(self.product.pk, {"is_active": False}, self.manager)
        self.assert_refused(Conflict, "product_inactive", self.create)

    def test_duplicate_code_in_other_case(self):
        first = self.create("B-001")
        error = self.assert_refused(Conflict, "code_taken", self.create, "b-001")
        self.assertIn(f"batch {first.pk}", error.message)

    def test_losing_a_race_is_still_a_named_conflict(self):
        self.create("B-001")
        real = services._require_code_free
        calls = []

        def miss_once(*args, **kwargs):
            # The first check runs before the other request has committed.
            calls.append(1)
            if len(calls) > 1:
                real(*args, **kwargs)

        with mock.patch.object(services, "_require_code_free", miss_once):
            self.assert_refused(Conflict, "code_taken", self.create, "B-001")

    def test_a_failure_while_posting_the_movement_leaves_nothing_behind(self):
        with mock.patch.object(
            services, "post_bird_movement", side_effect=RuntimeError("boom")
        ):
            self.assert_refused(RuntimeError, None, self.create)


class ChangeBatchStatusTests(BatchTestCase):
    def test_every_allowed_change(self):
        for old, new in ALLOWED_CHANGES:
            with self.subTest(change=f"{old} to {new}"):
                batch = self.batch_in(old)
                if (old, new) == ("ACTIVE", "COMPLETED"):
                    self.empty(batch)
                result = services.change_batch_status(batch.pk, new, self.manager)
                batch.refresh_from_db()
                self.assertEqual((result.status, batch.status), (new, new))
                entry = AuditLog.objects.first()  # newest first
                self.assertEqual(
                    (entry.action, entry.entity_type, entry.entity_id),
                    ("UPDATE", "BATCH", batch.pk),
                )
                self.assertEqual(
                    entry.changed_values, {"status": {"from": old, "to": new}}
                )

    def test_every_other_change_is_refused(self):
        for old in STATUSES:
            for new in STATUSES:
                if (old, new) in ALLOWED_CHANGES:
                    continue
                with self.subTest(change=f"{old} to {new}"):
                    batch = self.batch_in(old)
                    if old == new:
                        error, code = ValidationFailed, "nothing_to_change"
                    else:
                        error, code = Conflict, "status_change_not_allowed"
                    self.assert_refused(
                        error,
                        code,
                        services.change_batch_status,
                        batch.pk,
                        new,
                        self.manager,
                    )

    def test_a_batch_cannot_become_active_before_its_start_date(self):
        batch = self.create(start=self.today + timedelta(days=5), status="PLANNED")
        self.assert_refused(
            Conflict,
            "start_in_future",
            services.change_batch_status,
            batch.pk,
            "ACTIVE",
            self.manager,
        )

    def test_a_batch_cannot_be_completed_while_birds_are_left(self):
        batch = self.create(qty=10)
        self.assert_refused(
            Conflict,
            "stock_left",
            services.change_batch_status,
            batch.pk,
            "COMPLETED",
            self.manager,
        )

    def test_unknown_batch_and_bad_status(self):
        self.assert_refused(
            NotFound,
            "not_found",
            services.change_batch_status,
            999999,
            "ACTIVE",
            self.manager,
        )
        batch = self.create()
        for value in ("DONE", "active", None, 1):
            with self.subTest(value=value):
                error = self.assert_refused(
                    ValidationFailed,
                    "invalid_choice",
                    services.change_batch_status,
                    batch.pk,
                    value,
                    self.manager,
                )
                self.assertEqual(error.field, "new_status")


class DatabaseTests(BatchTestCase):
    """The second line of defence, for a write that skips the service."""

    def test_batch_constraints(self):
        self.create("B-001")
        for fields in (
            {"code": ""},
            {"code": "b-001"},
            {"code": "B-2", "expected_quantity": 0},
            {"code": "B-3", "expected_quantity": 1_000_001},
        ):
            with self.subTest(fields=fields):
                row = {
                    "product": self.product,
                    "start_date": self.today,
                    **fields,
                }
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Batch.objects.create(**row)

    def test_admin_is_read_only(self):
        boss = User.objects.create_superuser("root", "root@example.com", "pw-123456789")
        self.client.force_login(boss)
        for name in ("admin:farm_batch_add", "admin:farm_birdmovement_add"):
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)
