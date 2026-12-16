import uuid
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.test import TransactionTestCase

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from common.models import ImmutableRowError
from common.validators import MAX_QTY
from farm import selectors, services
from farm.models import BirdMovement
from farm import models as farm_models
from farm.testing import FarmTestCase, make_user
from users import roles

# type, quantity, reference_id: one valid movement of every kind.
VALID = [
    ("SALE", -5, 1),
    ("SALE_REVERSAL", 5, 1),
    ("RETURN", 3, 1),
    ("RETURN_REVERSAL", -3, 1),
    ("MORTALITY", -2, 1),
    ("MORTALITY_REVERSAL", 2, 1),
    ("ADJUSTMENT", -4, None),
    ("ADJUSTMENT", 4, None),
]


class MovementTestCase(FarmTestCase):
    def setUp(self):
        super().setUp()
        self.today = today()
        self.product = services.create_product("Broiler", self.manager)
        self.batch = services.create_batch(
            self.product.pk, "B-001", 1000, self.today, self.manager
        )

    def post(self, quantity, kind, reference, **kwargs):
        return services.post_bird_movement(
            kwargs.pop("batch_id", self.batch.pk),
            quantity,
            kind,
            reference,
            kwargs.pop("date", self.today),
            self.manager,
            **kwargs,
        )

    def counts(self):
        return BirdMovement.objects.count(), AuditLog.objects.count()

    def assert_refused(self, error, code, field, *args, **kwargs):
        before = self.counts()
        with self.assertRaises(error) as caught:
            self.post(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        if field:
            self.assertEqual(caught.exception.field, field)
        self.assertEqual(self.counts(), before)


class PostMovementTests(MovementTestCase):
    def test_every_kind_of_movement(self):
        for kind, quantity, reference in VALID:
            with self.subTest(kind=kind, quantity=quantity):
                movement = self.post(quantity, kind, reference, notes=" note ")
                movement.refresh_from_db()
                self.assertEqual(
                    (movement.type, movement.quantity, movement.reference_id),
                    (kind, quantity, reference),
                )
                self.assertEqual(
                    (movement.date, movement.notes, movement.created_by),
                    (self.today, "note", self.manager),
                )
        self.assertEqual(
            selectors.live_quantity(self.batch.pk),
            1000 + sum(quantity for _, quantity, _ in VALID),
        )

    def test_each_movement_is_audited(self):
        movement = self.post(-5, "SALE", 7, notes="x")
        entry = AuditLog.objects.first()  # newest first
        self.assertEqual(
            (entry.action, entry.entity_type, entry.entity_id, entry.user),
            ("CREATE", "BIRD_MOVEMENT", movement.pk, self.manager),
        )
        self.assertEqual(
            entry.changed_values,
            {
                "batch_id": self.batch.pk,
                "quantity": -5,
                "type": "SALE",
                "reference_id": 7,
                "date": self.today.isoformat(),
                "notes": "x",
            },
        )

    def test_the_sign_must_match_the_type(self):
        wrong = [
            ("INITIAL", -1, None),
            ("RETURN", -1, 1),
            ("SALE_REVERSAL", -1, 1),
            ("MORTALITY_REVERSAL", -1, 1),
            ("SALE", 1, 1),
            ("RETURN_REVERSAL", 1, 1),
            ("MORTALITY", 1, 1),
        ]
        for kind, quantity, reference in wrong:
            with self.subTest(kind=kind):
                self.assert_refused(
                    ValidationFailed, "wrong_sign", "signed_qty", quantity, kind, reference
                )

    def test_quantity_limits(self):
        for code, quantity in (
            ("out_of_range", 0),
            ("out_of_range", MAX_QTY + 1),
            ("out_of_range", -MAX_QTY - 1),
            ("invalid_type", True),
            ("invalid_type", 1.5),
        ):
            with self.subTest(quantity=quantity):
                self.assert_refused(
                    ValidationFailed, code, "signed_qty", quantity, "ADJUSTMENT", None
                )
        self.post(MAX_QTY, "ADJUSTMENT", None)

    def test_reference_rules(self):
        for code, kind, quantity, reference in (
            ("reference_not_allowed", "INITIAL", 5, 1),
            ("reference_not_allowed", "ADJUSTMENT", 5, 1),
            ("reference_required", "SALE", -5, None),
            ("invalid_type", "SALE", -5, 0),
            ("invalid_type", "SALE", -5, True),
            ("invalid_type", "SALE", -5, "1"),
            ("invalid_type", "SALE", -5, 2**31),
        ):
            with self.subTest(kind=kind, reference=reference):
                self.assert_refused(
                    ValidationFailed, code, "reference_id", quantity, kind, reference
                )

    def test_type_date_and_notes(self):
        self.assert_refused(
            ValidationFailed, "invalid_choice", "type", -5, "BOGUS", 1
        )
        for value in (None, "2026-01-01", self.today.isoformat()):
            with self.subTest(date=value):
                self.assert_refused(
                    ValidationFailed, "invalid_type", "date", 5, "ADJUSTMENT", None, date=value
                )
        self.assert_refused(
            ValidationFailed, "too_long", "notes", 5, "ADJUSTMENT", None, notes="a" * 2001
        )

    def test_unknown_batch(self):
        self.assert_refused(
            NotFound, "not_found", None, 5, "ADJUSTMENT", None, batch_id=999999
        )

    def test_available_stock_may_reach_zero_but_not_go_below(self):
        before = self.counts()
        with self.assertRaises(Conflict) as caught, transaction.atomic():
            self.post(-1001, "SALE", 1)
        self.assertEqual(caught.exception.code, "insufficient_stock")
        # The failed movement and its audit entry were rolled back with it.
        self.assertEqual(self.counts(), before)
        self.post(-1000, "SALE", 1)
        self.assertEqual(selectors.available_quantity(self.batch.pk), 0)

    def test_the_same_record_cannot_be_posted_twice(self):
        self.post(-5, "SALE", 5)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.post(-5, "SALE", 5)

    def test_request_key_is_saved_and_unique(self):
        key = uuid.uuid4()
        movement = self.post(1, "ADJUSTMENT", None, request_key=key)
        movement.refresh_from_db()
        self.assertEqual(movement.request_key, key)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.post(1, "ADJUSTMENT", None, request_key=str(key))
        self.assert_refused(
            ValidationFailed, "invalid_request_key", "request_key", 1, "ADJUSTMENT", None, request_key="nope"
        )


class LedgerTests(MovementTestCase):
    def test_posted_rows_cannot_be_changed_or_deleted(self):
        movement = BirdMovement.objects.get()
        movement.notes = "changed"
        for action in (
            movement.save,
            movement.delete,
            lambda: BirdMovement.objects.update(notes="x"),
            lambda: BirdMovement.objects.filter(pk=movement.pk).delete(),
            lambda: BirdMovement.objects.bulk_update([movement], ["notes"]),
        ):
            with self.assertRaises(ImmutableRowError):
                action()

    def test_database_rules(self):
        for fields in (
            {"quantity": 0, "type": "ADJUSTMENT"},
            {"quantity": 5, "type": "SALE", "reference_id": 1},
            {"quantity": -5, "type": "RETURN", "reference_id": 1},
            {"quantity": -5, "type": "INITIAL"},
            {"quantity": 5, "type": "INITIAL", "reference_id": 3},
            {"quantity": -5, "type": "SALE"},
            {"quantity": 5, "type": "ADJUSTMENT", "reference_id": 1},
            # The batch already has its one INITIAL movement.
            {"quantity": 5, "type": "INITIAL"},
        ):
            with self.subTest(fields=fields):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    BirdMovement.objects.create(
                        batch=self.batch,
                        date=self.today,
                        created_by=self.manager,
                        **fields,
                    )

    def test_two_batches_may_each_have_an_initial_and_the_same_adjustment(self):
        other = services.create_batch(
            self.product.pk, "B-002", 50, self.today - timedelta(days=1), self.manager
        )
        self.post(1, "ADJUSTMENT", None)
        self.post(1, "ADJUSTMENT", None, batch_id=other.pk)
        self.assertEqual(BirdMovement.objects.filter(type="INITIAL").count(), 2)


class LockTests(MovementTestCase):
    def test_returns_the_locked_batch(self):
        self.assertEqual(services.acquire_batch_lock(self.batch.pk), self.batch)

    def test_unknown_batch(self):
        with self.assertRaises(NotFound):
            services.acquire_batch_lock(999999)


class SelectorTests(MovementTestCase):
    def test_live_and_available_follow_the_ledger(self):
        self.assertEqual(selectors.live_quantity(self.batch.pk), 1000)
        self.post(-5, "MORTALITY", 1)
        self.post(-20, "SALE", 1)
        self.assertEqual(selectors.live_quantity(self.batch.pk), 975)
        self.assertEqual(selectors.available_quantity(self.batch.pk), 975)

    def test_figures_are_per_batch_and_zero_for_an_unknown_batch(self):
        services.create_batch(self.product.pk, "B-002", 50, self.today, self.manager)
        self.assertEqual(selectors.live_quantity(self.batch.pk), 1000)
        self.assertEqual(selectors.live_quantity(999999), 0)

    def test_quarantine_placeholder_is_replaced_in_step_9(self):
        # Build step 9 adds QuarantineEvent. When it does, this test fails:
        # replace selectors.quarantined_quantity (it returns 0 as a
        # placeholder) with the formula of section 5.2, then delete this test.
        self.assertFalse(hasattr(farm_models, "QuarantineEvent"))
        self.assertEqual(selectors.quarantined_quantity(self.batch.pk), 0)


class OutsideTransactionTests(TransactionTestCase):
    """Internal functions refuse to run outside a transaction (§2.4.5)."""

    def test_refused_outside_a_transaction(self):
        from django.core.management import call_command
        from io import StringIO

        call_command("setup_roles", stdout=StringIO())
        manager = make_user("manager", roles.FARM_MANAGER)
        product = services.create_product("Broiler", manager)
        batch = services.create_batch(product.pk, "B-001", 10, today(), manager)
        with self.assertRaises(RuntimeError):
            services.post_bird_movement(
                batch.pk, 1, "ADJUSTMENT", None, today(), manager
            )
        with self.assertRaises(RuntimeError):
            services.acquire_batch_lock(batch.pk)
