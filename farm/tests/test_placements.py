"""Step 26c3a: birds enter a batch by placements, and a batch can be edited."""

import uuid
from datetime import timedelta

from django.core.exceptions import PermissionDenied

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from farm import selectors, services
from farm.models import Batch, BirdMovement
from farm.tests.testing import FarmTestCase, make_user
from users import roles


class PlacementCase(FarmTestCase):
    def setUp(self):
        super().setUp()
        self.today = today()
        self.product = services.create_product("Broiler", self.manager, sku="BR-01")
        self.batch = services.create_batch(
            self.product.pk, "B-001", None, self.today - timedelta(days=5), self.manager
        )
        self.staff = make_user("staff", roles.FARM_STAFF)

    def counts(self):
        return (BirdMovement.objects.count(), AuditLog.objects.count())

    def refused(self, error, code, call, *args, **kwargs):
        before = self.counts()
        with self.assertRaises(error) as caught:
            call(*args, **kwargs)
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.counts(), before)
        return caught.exception


class PlaceBirdsTests(PlacementCase):
    def test_places_birds_and_audits(self):
        move = services.place_birds(self.batch.pk, 400, None, self.manager, notes="chicks")
        self.assertEqual(
            (move.type, move.quantity, move.reference_id, move.date, move.notes),
            ("PLACEMENT", 400, None, self.today, "chicks"),
        )
        self.assertEqual(selectors.live_quantity(self.batch.pk), 400)
        self.assertTrue(
            AuditLog.objects.filter(
                action="CREATE", entity_type="BIRD_MOVEMENT", entity_id=move.pk
            ).exists()
        )

    def test_a_batch_may_have_several_placements_on_set_dates(self):
        services.place_birds(self.batch.pk, 100, self.today - timedelta(days=4), self.manager)
        services.place_birds(self.batch.pk, 50, None, self.manager)
        self.assertEqual(selectors.birds_placed(self.batch.pk), 150)

    def test_the_date_is_not_before_the_batch_start(self):
        self.refused(
            ValidationFailed,
            "date_too_early",
            services.place_birds,
            self.batch.pk,
            10,
            self.today - timedelta(days=6),
            self.manager,
        )

    def test_a_batch_that_has_not_started_takes_no_birds(self):
        later = services.create_batch(
            self.product.pk, "LATER", None, self.today + timedelta(days=3),
            self.manager, status="PLANNED",
        )
        self.refused(
            Conflict, "batch_not_started", services.place_birds, later.pk, 10, None, self.manager
        )

    def test_a_closed_batch_takes_no_birds(self):
        for number, status in enumerate(("COMPLETED", "CANCELLED")):
            batch = services.create_batch(
                self.product.pk, f"C-{number}", None, self.today, self.manager
            )
            services.change_batch_status(batch.pk, status, self.manager)
            with self.subTest(status=status):
                self.refused(
                    Conflict, "batch_closed", services.place_birds, batch.pk, 10, None, self.manager
                )

    def test_bad_input_and_unknown_batch(self):
        for code, qty in (("out_of_range", 0), ("out_of_range", 1_000_001), ("invalid_type", True)):
            with self.subTest(qty=qty):
                self.refused(
                    ValidationFailed, code, services.place_birds, self.batch.pk, qty, None, self.manager
                )
        self.refused(NotFound, None, services.place_birds, 999999, 5, None, self.manager)

    def test_only_a_manager_may_place_birds(self):
        for user in (self.staff, make_user("nobody")):
            with self.subTest(user=user.username):
                self.refused(
                    PermissionDenied, None, services.place_birds, self.batch.pk, 5, None, user
                )

    def test_a_repeated_request_key_places_once(self):
        key = uuid.uuid4()
        first = services.place_birds(self.batch.pk, 30, None, self.manager, request_key=key)
        before = self.counts()
        again = services.place_birds(self.batch.pk, 30, None, self.manager, request_key=str(key))
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(self.counts(), before)


class VoidPlacementTests(PlacementCase):
    def setUp(self):
        super().setUp()
        self.placed = services.place_birds(self.batch.pk, 100, None, self.manager)

    def test_voids_with_a_reversal_dated_today(self):
        reversal = services.void_placement(self.placed.pk, "wrong count", self.manager)
        self.assertEqual(
            (reversal.type, reversal.quantity, reversal.reference_id, reversal.date, reversal.notes),
            ("PLACEMENT_REVERSAL", -100, self.placed.pk, self.today, "wrong count"),
        )
        self.assertEqual(selectors.live_quantity(self.batch.pk), 0)
        self.assertEqual(selectors.birds_placed(self.batch.pk), 0)
        entry = AuditLog.objects.get(
            action="VOID", entity_type="BIRD_MOVEMENT", entity_id=self.placed.pk
        )
        self.assertEqual(entry.changed_values["void_reason"], "wrong count")

    def test_a_placement_is_voided_once(self):
        services.void_placement(self.placed.pk, "wrong count", self.manager)
        self.refused(
            Conflict, "already_voided", services.void_placement, self.placed.pk, "again", self.manager
        )

    def test_refused_when_the_birds_are_gone(self):
        services.record_mortality(self.batch.pk, 95, None, self.manager)
        self.refused(
            Conflict, "placement_birds_gone", services.void_placement,
            self.placed.pk, "wrong count", self.manager,
        )

    def test_refused_when_the_birds_are_in_quarantine(self):
        services.quarantine_stock(self.batch.pk, 60, "sick", self.manager)
        self.refused(
            Conflict, "placement_birds_gone", services.void_placement,
            self.placed.pk, "wrong count", self.manager,
        )

    def test_only_a_placement_can_be_voided(self):
        adjustment = services.adjust_stock(self.batch.pk, 5, "recount", self.manager)
        self.refused(
            ValidationFailed, "not_a_placement", services.void_placement,
            adjustment.pk, "wrong", self.manager,
        )
        self.refused(NotFound, None, services.void_placement, 999999, "wrong", self.manager)

    def test_a_reason_is_needed_and_the_permission_checked(self):
        self.refused(
            ValidationFailed, "required", services.void_placement, self.placed.pk, " ", self.manager
        )
        self.refused(
            PermissionDenied, None, services.void_placement, self.placed.pk, "wrong", self.staff
        )

    def test_a_closed_batch_takes_no_more_birds_after_a_void(self):
        services.void_placement(self.placed.pk, "wrong count", self.manager)
        services.change_batch_status(self.batch.pk, "COMPLETED", self.manager)
        self.refused(
            Conflict, "batch_closed", services.place_birds, self.batch.pk, 1, None, self.manager
        )


class NotStartedGuardTests(PlacementCase):
    def setUp(self):
        super().setUp()
        self.later = services.create_batch(
            self.product.pk, "LATER", None, self.today + timedelta(days=3),
            self.manager, status="PLANNED",
        )

    def test_correction_deaths_and_quarantine_are_refused(self):
        for call, args in (
            (services.adjust_stock, (self.later.pk, 5, "recount", self.manager)),
            (services.record_mortality, (self.later.pk, 1, None, self.manager)),
            (services.quarantine_stock, (self.later.pk, 1, "sick", self.manager)),
        ):
            with self.subTest(call=call.__name__):
                self.refused(Conflict, "batch_not_started", call, *args)


class UpdateBatchTests(PlacementCase):
    def change(self, changes, batch=None):
        return services.update_batch((batch or self.batch).pk, changes, self.manager)

    def test_changes_fields_and_audits_only_what_changed(self):
        before = AuditLog.objects.count()
        batch = self.change({"code": "new-1", "notes": " hello ", "expected_quantity": 900})
        batch.refresh_from_db()
        self.assertEqual((batch.code, batch.notes, batch.expected_quantity), ("NEW-1", "hello", 900))
        entry = AuditLog.objects.filter(action="UPDATE", entity_type="BATCH").latest("pk")
        self.assertEqual(AuditLog.objects.count(), before + 1)
        self.assertEqual(set(entry.changed_values), {"code", "notes", "expected_quantity"})

    def test_a_note_and_an_expected_number_can_be_cleared(self):
        self.change({"notes": "x", "expected_quantity": 5})
        batch = self.change({"notes": None, "expected_quantity": None})
        self.assertEqual((batch.notes, batch.expected_quantity), ("", None))

    def test_refusals(self):
        for error, code, changes in (
            (ValidationFailed, "nothing_to_change", {}),
            (ValidationFailed, "nothing_to_change", {"code": "b-001"}),
            (ValidationFailed, "unknown_field", {"status": "ACTIVE"}),
            (ValidationFailed, "required", {"code": None}),
            (ValidationFailed, "required", {"start_date": None}),
            (ValidationFailed, "out_of_range", {"expected_quantity": 0}),
            (ValidationFailed, "invalid_code", {"code": "a b"}),
            (ValidationFailed, "invalid_type", {"start_date": "2026-01-01"}),
        ):
            with self.subTest(changes=changes):
                self.refused(error, code, self.change, changes)

    def test_a_code_used_by_another_batch_is_refused(self):
        other = services.create_batch(self.product.pk, "B-002", None, self.today, self.manager)
        self.refused(Conflict, "code_taken", self.change, {"code": "b-002"})
        self.assertEqual(Batch.objects.get(pk=other.pk).code, "B-002")

    def test_a_closed_batch_is_not_edited(self):
        done = services.create_batch(self.product.pk, "DONE", None, self.today, self.manager)
        services.change_batch_status(done.pk, "CANCELLED", self.manager)
        self.refused(Conflict, "batch_closed", self.change, {"notes": "x"}, done)

    def test_the_product_can_change_only_before_any_bird_moves(self):
        other = services.create_product("Layer", self.manager)
        batch = self.change({"product_id": other.pk})
        self.assertEqual(batch.product_id, other.pk)
        services.place_birds(self.batch.pk, 10, None, self.manager)
        self.refused(Conflict, "product_locked", self.change, {"product_id": self.product.pk})

    def test_the_product_must_exist_and_be_active(self):
        retired = services.create_product("Old", self.manager)
        services.update_product(retired.pk, {"is_active": False}, self.manager)
        self.refused(Conflict, "product_inactive", self.change, {"product_id": retired.pk})
        self.refused(NotFound, None, self.change, {"product_id": 999999})

    def test_permission_and_unknown_batch(self):
        self.refused(
            PermissionDenied, None, services.update_batch, self.batch.pk, {"notes": "x"}, self.staff
        )
        self.refused(NotFound, None, services.update_batch, 999999, {"notes": "x"}, self.manager)


class StartDateRuleTests(PlacementCase):
    """Moving the start date may not leave events standing before it."""

    def move_to(self, days_ago):
        return services.update_batch(
            self.batch.pk, {"start_date": self.today - timedelta(days=days_ago)}, self.manager
        )

    def test_a_batch_with_no_activity_can_start_any_day(self):
        self.move_to(2)
        self.assertEqual(
            Batch.objects.get(pk=self.batch.pk).start_date, self.today - timedelta(days=2)
        )

    def test_moving_earlier_is_always_allowed(self):
        services.place_birds(self.batch.pk, 10, None, self.manager)
        self.move_to(20)

    def test_a_standing_placement_blocks_a_later_start_and_names_the_date(self):
        services.place_birds(self.batch.pk, 10, self.today - timedelta(days=4), self.manager)
        error = self.refused(ValidationFailed, "start_date_after_activity", self.move_to, 2)
        self.assertEqual(error.field, "start_date")
        self.assertIn((self.today - timedelta(days=4)).isoformat(), error.message)
        self.move_to(4)  # the same day as the placement is fine

    def test_a_voided_placement_no_longer_blocks(self):
        placed = services.place_birds(self.batch.pk, 10, self.today - timedelta(days=4), self.manager)
        services.void_placement(placed.pk, "wrong batch", self.manager)
        self.move_to(2)

    def test_every_kind_of_standing_event_blocks(self):
        day = self.today - timedelta(days=4)
        makers = {
            "adjustment": lambda b: services.adjust_stock(b, 1, "recount", self.manager, date=day),
            "death": lambda b: services.record_mortality(b, 1, day, self.manager),
            "quarantine": lambda b: services.quarantine_stock(b, 1, "sick", self.manager, date=day),
        }
        for name, make in makers.items():
            with self.subTest(event=name):
                self.batch = services.create_batch(
                    self.product.pk, f"E-{name}", 100, self.today - timedelta(days=5), self.manager
                )
                make(self.batch.pk)
                self.refused(ValidationFailed, "start_date_after_activity", self.move_to, 3)

    def test_a_voided_death_does_not_block(self):
        day = self.today - timedelta(days=4)
        placed = services.place_birds(self.batch.pk, 100, day, self.manager)
        death = services.record_mortality(self.batch.pk, 1, day, self.manager)
        services.void_mortality(death.pk, "typed twice", self.manager)
        self.assertEqual(selectors.earliest_batch_activity(self.batch.pk), day)
        services.void_placement(placed.pk, "wrong batch", self.manager)
        self.assertIsNone(selectors.earliest_batch_activity(self.batch.pk))
        self.move_to(2)

    def test_an_active_batch_cannot_get_a_future_start(self):
        error = self.refused(
            ValidationFailed,
            "start_in_future",
            services.update_batch,
            self.batch.pk,
            {"start_date": self.today + timedelta(days=2)},
            self.manager,
        )
        self.assertEqual(error.field, "start_date")

    def test_a_planned_batch_can_be_moved_into_the_future(self):
        later = services.create_batch(
            self.product.pk, "LATER", None, self.today + timedelta(days=3),
            self.manager, status="PLANNED",
        )
        moved = services.update_batch(
            later.pk, {"start_date": self.today + timedelta(days=9)}, self.manager
        )
        self.assertEqual(moved.start_date, self.today + timedelta(days=9))
