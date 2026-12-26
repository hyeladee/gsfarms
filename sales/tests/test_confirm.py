from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.exceptions import PermissionDenied

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from farm import services as farm_services
from farm.models import BirdMovement
from farm.selectors import available_quantity
from finance import services as finance_services
from sales import selectors, services
from sales.models import Sale
from sales.tests.testing import SalesTestCase


class ConfirmTestCase(SalesTestCase):
    def draft(self, qty=10, price="100.00", batch=None):
        sale = services.create_draft_sale(self.customer.pk, self.staff)
        self.add_item(sale, qty, price, batch=batch)
        return sale

    def confirm(self, sale, date=None, user=None):
        return services.confirm_sale(sale.pk, user or self.manager, date)

    def refused(self, error, code, sale, **kwargs):
        with self.assertRaises(error) as caught:
            self.confirm(sale, **kwargs)
        self.assertEqual(caught.exception.code, code)
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.DRAFT)
        self.assertEqual(BirdMovement.objects.filter(type="SALE").count(), 0)
        return caught.exception


class ConfirmTests(ConfirmTestCase):
    def test_confirms_and_posts_one_movement_per_item(self):
        sale = self.draft(10)
        second = self.add_item(sale, 5, "80.00", batch=self.new_batch("B-002", 50))
        first = sale.items.order_by("pk").first()
        before = available_quantity(self.batch.pk)
        result = self.confirm(sale)
        self.assertEqual(result.pk, sale.pk)
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.CONFIRMED)
        self.assertEqual(sale.date, today())
        self.assertIsNotNone(sale.confirmed_at)
        movements = BirdMovement.objects.filter(type="SALE").order_by("pk")
        self.assertEqual(
            [(m.batch_id, m.quantity, m.reference_id, m.date, m.created_by) for m in movements],
            [
                (self.batch.pk, -10, first.pk, today(), self.manager),
                (second.batch_id, -5, second.pk, today(), self.manager),
            ],
        )
        self.assertEqual(available_quantity(self.batch.pk), before - 10)
        self.assertEqual(available_quantity(second.batch_id), 45)

    def test_audited_in_the_same_transaction(self):
        sale = self.draft(10, "100.00")
        self.confirm(sale)
        entry = AuditLog.objects.filter(action="CONFIRM").get()
        self.assertEqual((entry.entity_type, entry.entity_id), ("SALE", sale.pk))
        self.assertEqual(entry.user, self.manager)
        self.assertEqual(entry.changed_values["total"], "1000.00")
        self.assertEqual(entry.changed_values["date"], today().isoformat())

    def test_a_discount_counts_in_the_total(self):
        sale = self.draft(10, "100.00")
        services.update_draft_sale(sale.pk, {"discount": Decimal("150.00")}, self.staff)
        self.confirm(sale)
        self.assertEqual(selectors.total(sale.pk), Decimal("850.00"))
        self.assertEqual(AuditLog.objects.get(action="CONFIRM").changed_values["total"], "850.00")

    def test_admin_can_confirm_too(self):
        self.confirm(self.draft(), user=self.admin)

    def test_the_other_roles_are_refused(self):
        sale = self.draft()
        for user in (self.staff, self.accountant, self.viewer, self.farm_staff):
            with self.subTest(user=user.username):
                with self.assertRaises(PermissionDenied):
                    self.confirm(sale, user=user)
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.DRAFT)

    def test_unknown_sale(self):
        with self.assertRaises(NotFound):
            services.confirm_sale(999999, self.manager)

    def test_a_confirmed_sale_cannot_be_confirmed_again(self):
        sale = self.draft()
        self.confirm(sale)
        with self.assertRaises(Conflict) as caught:
            self.confirm(sale)
        self.assertEqual(caught.exception.code, "not_a_draft")
        self.assertEqual(BirdMovement.objects.filter(type="SALE").count(), 1)

    def test_a_confirmed_sale_cannot_be_edited(self):
        sale = self.draft()
        self.confirm(sale)
        with self.assertRaises(Conflict):
            services.update_draft_sale(sale.pk, {"discount": Decimal("1.00")}, self.staff)
        with self.assertRaises(Conflict):
            self.add_item(sale)

    def test_a_cancelled_sale_cannot_be_confirmed(self):
        sale = self.draft()
        Sale.objects.filter(pk=sale.pk).update(status=Sale.Status.CANCELLED)
        with self.assertRaises(Conflict) as caught:
            self.confirm(sale)
        self.assertEqual(caught.exception.code, "not_a_draft")

    def test_a_sale_needs_items(self):
        sale = services.create_draft_sale(self.customer.pk, self.staff)
        self.refused(Conflict, "no_items", sale)

    def test_a_sale_must_be_worth_something(self):
        free = self.draft(10, "0.00")
        self.refused(Conflict, "sale_has_no_value", free)
        whole = self.draft(10, "100.00")
        services.update_draft_sale(whole.pk, {"discount": Decimal("1000.00")}, self.staff)
        self.refused(Conflict, "sale_has_no_value", whole)

    def test_a_discount_above_the_subtotal_is_refused(self):
        # A draft cannot get here through the services. This is the last guard.
        sale = self.draft(10, "100.00")
        Sale.objects.filter(pk=sale.pk).update(discount=Decimal("1500.00"))
        self.refused(Conflict, "discount_would_exceed_subtotal", sale)


class ConfirmDateTests(ConfirmTestCase):
    def test_a_past_date_is_used_for_the_sale_and_the_movement(self):
        sale = self.draft()
        day = today() - timedelta(days=2)
        self.confirm(sale, date=day)
        sale.refresh_from_db()
        self.assertEqual(sale.date, day)
        self.assertEqual(BirdMovement.objects.get(type="SALE").date, day)

    def test_future_dates_are_refused(self):
        self.refused(
            ValidationFailed, "date_in_future", self.draft(), date=today() + timedelta(days=1)
        )

    def test_more_than_the_backdate_window_is_refused(self):
        self.batch_start = today() - timedelta(days=3)
        error = self.refused(
            ValidationFailed, "date_too_old", self.draft(), date=today() - timedelta(days=400)
        )
        self.assertEqual(error.field, "date")

    def test_not_before_the_batch_started(self):
        sale = self.draft()  # the batch started 3 days ago
        self.refused(
            ValidationFailed, "date_too_early", sale, date=today() - timedelta(days=4)
        )
        self.confirm(sale, date=today() - timedelta(days=3))

    def test_the_latest_batch_start_counts(self):
        sale = self.draft()
        newer = farm_services.create_batch(
            self.product.pk, "B-009", 50, today() - timedelta(days=1), self.admin
        )
        self.add_item(sale, 5, batch=newer)
        self.refused(
            ValidationFailed, "date_too_early", sale, date=today() - timedelta(days=2)
        )

    def test_dates_up_to_the_lock_date_are_refused(self):
        finance_services.set_lock_date(today() - timedelta(days=1), "Month closed", self.admin)
        sale = self.draft()
        error = self.refused(ValidationFailed, "period_locked", sale, date=today() - timedelta(days=1))
        self.assertEqual(error.field, "date")
        self.refused(ValidationFailed, "period_locked", sale, date=today() - timedelta(days=2))
        self.confirm(sale)  # today is after the lock date

    def test_the_day_after_the_lock_date_is_allowed(self):
        finance_services.set_lock_date(today() - timedelta(days=2), "Month closed", self.admin)
        sale = self.draft()
        self.confirm(sale, date=today() - timedelta(days=1))

    def test_a_bad_date_type_is_refused(self):
        sale = self.draft()
        for value in ("2026-01-01", 5):
            with self.subTest(value=value):
                with self.assertRaises(ValidationFailed):
                    self.confirm(sale, date=value)


class ConfirmChecksTests(ConfirmTestCase):
    def test_an_inactive_product_is_refused(self):
        sale = self.draft()
        farm_services.update_product(self.product.pk, {"is_active": False}, self.admin)
        self.refused(Conflict, "product_not_active", sale)

    def test_a_batch_that_is_no_longer_active_is_refused(self):
        sale = self.draft()
        farm_services.change_batch_status(self.batch.pk, "CANCELLED", self.admin)
        self.refused(Conflict, "batch_not_active", sale)

    def test_stock_that_has_gone_is_refused(self):
        sale = self.draft(10)
        farm_services.adjust_stock(self.batch.pk, -995, "Recount", self.admin)
        error = self.refused(Conflict, "insufficient_stock", sale)
        self.assertIn("5 birds available", str(error))

    def test_exactly_the_stock_that_is_left_is_allowed(self):
        sale = self.draft(10)
        farm_services.adjust_stock(self.batch.pk, -990, "Recount", self.admin)
        self.confirm(sale)
        self.assertEqual(available_quantity(self.batch.pk), 0)

    def test_lines_on_one_batch_are_added_together(self):
        sale = self.draft(60)
        self.add_item(sale, 60)  # 120 of 1000 is fine when added
        farm_services.adjust_stock(self.batch.pk, -900, "Recount", self.admin)  # 100 left
        # 60 + 60 = 120 > 100 although each line alone fits
        self.refused(Conflict, "insufficient_stock", sale)

    def test_a_failure_on_the_last_item_undoes_everything(self):
        sale = self.draft(10)
        other = self.new_batch("B-002", 50)
        self.add_item(sale, 20, batch=other)
        farm_services.adjust_stock(other.pk, -45, "Recount", self.admin)
        before = available_quantity(self.batch.pk)
        self.refused(Conflict, "insufficient_stock", sale)
        self.assertEqual(available_quantity(self.batch.pk), before)
        self.assertEqual(AuditLog.objects.filter(action="CONFIRM").count(), 0)

    def test_a_failure_while_posting_undoes_everything(self):
        sale = self.draft(10)
        self.add_item(sale, 20, batch=self.new_batch("B-002", 50))
        real = farm_services.post_bird_movement
        calls = []

        def second_one_fails(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise RuntimeError("boom")
            return real(*args, **kwargs)

        with mock.patch("sales.services.post_bird_movement", second_one_fails):
            with self.assertRaises(RuntimeError):
                self.confirm(sale)
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.DRAFT)
        self.assertEqual(BirdMovement.objects.filter(type="SALE").count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="CONFIRM").count(), 0)


class LockOrderTests(ConfirmTestCase):
    def test_period_lock_then_sale_row_then_batches(self):
        sale = self.draft(10)
        self.add_item(sale, 5, batch=self.new_batch("B-002", 50))
        order = []

        def record(name, real):
            def wrapper(*args, **kwargs):
                order.append(name)
                return real(*args, **kwargs)

            return wrapper

        with mock.patch(
            "sales.services.acquire_period_lock", record("period", services.acquire_period_lock)
        ), mock.patch(
            "sales.services._lock_draft", record("sale", services._lock_draft)
        ), mock.patch(
            "sales.services.acquire_batch_lock", record("batch", services.acquire_batch_lock)
        ):
            self.confirm(sale)
        self.assertEqual(order, ["period", "sale", "batch", "batch"])

    def test_batches_are_locked_in_ascending_id(self):
        newer = self.new_batch("B-002", 50)
        sale = services.create_draft_sale(self.customer.pk, self.staff)
        self.add_item(sale, 5, batch=newer)  # the higher id is added first
        self.add_item(sale, 5, batch=self.batch)
        locked = []
        real = services.acquire_batch_lock
        with mock.patch(
            "sales.services.acquire_batch_lock",
            lambda batch_id: (locked.append(batch_id), real(batch_id))[1],
        ):
            self.confirm(sale)
        self.assertEqual(locked, sorted(locked))
        self.assertEqual(len(locked), 2)


class BatchCancelRuleTests(ConfirmTestCase):
    def test_a_batch_with_a_confirmed_sale_cannot_be_cancelled(self):
        self.confirm(self.draft())
        with self.assertRaises(Conflict) as caught:
            farm_services.change_batch_status(self.batch.pk, "CANCELLED", self.admin)
        self.assertEqual(caught.exception.code, "batch_has_sales")

    def test_a_draft_does_not_stop_a_cancel(self):
        sale = self.draft()
        farm_services.change_batch_status(self.batch.pk, "CANCELLED", self.admin)
        self.refused(Conflict, "batch_not_active", sale)

    def test_the_selector(self):
        sale = self.draft()
        self.assertFalse(selectors.batch_has_confirmed_sale(self.batch.pk))
        self.confirm(sale)
        self.assertTrue(selectors.batch_has_confirmed_sale(self.batch.pk))
        self.assertFalse(selectors.batch_has_confirmed_sale(self.new_batch("B-3", 5).pk))


class SelectorTests(ConfirmTestCase):
    def test_total_and_batch_ids(self):
        sale = self.draft(10, "100.00")
        self.add_item(sale, 2, "50.00", batch=self.new_batch("B-002", 50))
        self.add_item(sale, 1, "10.00")
        services.update_draft_sale(sale.pk, {"discount": Decimal("10.00")}, self.staff)
        self.assertEqual(selectors.total(sale.pk), Decimal("1100.00"))
        self.assertEqual(selectors.batch_ids(sale.pk), sorted(selectors.batch_ids(sale.pk)))
        self.assertEqual(len(selectors.batch_ids(sale.pk)), 2)
        self.assertEqual(selectors.total(999999), Decimal("0.00"))
