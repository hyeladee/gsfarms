"""Step 16: record_return, void_return and the return figures (§6.2, §6.3)."""

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction

from audit.models import AuditLog
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from common.models import ImmutableRowError
from farm import services as farm_services
from farm.models import BirdMovement, QuarantineEvent
from farm.selectors import available_quantity, live_quantity, quarantined_quantity
from sales import selectors, services
from sales.models import SaleReturn, SaleReturnItem
from sales.shapes import ReturnLine
from sales.testing import SalesTestCase


class ReturnTestCase(SalesTestCase):
    def setUp(self):
        super().setUp()
        self.second = self.new_batch("B-002", 500)
        self.sale = services.create_draft_sale(self.customer.pk, self.staff)
        self.one = self.add_item(self.sale, 100, "4500.00")
        self.two = self.add_item(self.sale, 20, "4500.00", batch=self.second)
        self.sale = services.confirm_sale(self.sale.pk, self.manager)

    def record(self, *lines, date=None, reason="Sick on arrival", user=None, **kwargs):
        lines = lines or ((self.one, 10),)
        return services.record_return(
            self.sale.pk,
            [ReturnLine(item.pk, qty) for item, qty in lines],
            date,
            reason,
            user or self.manager,
            **kwargs,
        )

    def stock(self, batch=None):
        pk = (batch or self.batch).pk
        return live_quantity(pk), quarantined_quantity(pk), available_quantity(pk)

    def written(self):
        return (
            SaleReturn.objects.count(),
            SaleReturnItem.objects.count(),
            BirdMovement.objects.count(),
            QuarantineEvent.objects.count(),
            AuditLog.objects.count(),
        )

    def refused(self, error, code, call):
        before = self.written()
        with self.assertRaises(error) as caught:
            call()
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.written(), before)


class RecordReturnTests(ReturnTestCase):
    def test_birds_come_back_into_quarantine_of_their_own_batch(self):
        record = self.record((self.one, 10), (self.two, 5), notes=" at gate ")
        self.assertEqual(self.stock(), (910, 10, 900))
        self.assertEqual(self.stock(self.second), (485, 5, 480))
        self.assertEqual((record.status, record.date, record.notes), ("POSTED", today(), "at gate"))
        for line in record.items.all():
            movement = BirdMovement.objects.get(type="RETURN", reference_id=line.pk)
            start = QuarantineEvent.objects.get(type="START", reference_id=line.pk)
            self.assertEqual((movement.quantity, start.quantity), (line.quantity,) * 2)
            self.assertEqual((movement.date, start.date), (today(), today()))
            self.assertEqual(movement.batch_id, line.sale_item.batch_id)
            self.assertEqual(start.batch_id, line.sale_item.batch_id)
            self.assertEqual(start.reason, f"Returned: sale {self.sale.sale_number}")

    def test_it_is_audited(self):
        record = self.record()
        log = AuditLog.objects.filter(action="CREATE").order_by("-pk").first()
        self.assertEqual(log.entity_id, record.pk)

    def test_money_is_not_touched(self):
        before = (selectors.total(self.sale.pk), selectors.outstanding_balance(self.sale.pk))
        self.record()
        self.assertEqual(
            (selectors.total(self.sale.pk), selectors.outstanding_balance(self.sale.pk)), before
        )

    def test_figures_and_status(self):
        self.assertEqual(selectors.return_status(self.sale.pk), "NONE")
        self.record((self.one, 60))
        self.assertEqual(selectors.returned_quantity(self.one.pk), 60)
        self.assertEqual(selectors.returnable_quantity(self.one.pk), 40)
        self.assertEqual(selectors.return_status(self.sale.pk), "PARTIAL")
        self.record((self.one, 40), (self.two, 20))
        self.assertEqual(selectors.returnable_quantity(self.one.pk), 0)
        self.assertEqual(selectors.return_status(self.sale.pk), "FULL")

    def test_no_more_than_is_left_can_come_back(self):
        self.refused(Conflict, "return_exceeds_sold", lambda: self.record((self.one, 101)))
        self.record((self.one, 100))
        self.refused(Conflict, "return_exceeds_sold", lambda: self.record((self.one, 1)))

    def test_one_bad_line_stops_the_whole_return(self):
        self.refused(
            Conflict,
            "return_exceeds_sold",
            lambda: self.record((self.one, 1), (self.two, 21)),
        )

    def test_the_same_line_twice_is_refused(self):
        self.refused(
            ValidationFailed, "duplicate_item",
            lambda: self.record((self.one, 1), (self.one, 1)),
        )

    def test_bad_input(self):
        def call(items, reason="Sick birds"):
            return lambda: services.record_return(
                self.sale.pk, items, None, reason, self.manager
            )

        self.refused(ValidationFailed, "no_items", call([]))
        self.refused(ValidationFailed, "invalid_type", call(None))
        self.refused(ValidationFailed, "invalid_type", call([(self.one.pk, 1)]))
        self.refused(ValidationFailed, "invalid_type", call([ReturnLine(True, 1)]))
        self.refused(ValidationFailed, None, call([ReturnLine(self.one.pk, 0)]))
        self.refused(ValidationFailed, "required", call([ReturnLine(self.one.pk, 1)], "  "))

    def test_a_line_of_another_sale_is_not_found(self):
        other = services.create_draft_sale(self.customer.pk, self.staff)
        item = self.add_item(other)
        services.confirm_sale(other.pk, self.manager)
        self.refused(NotFound, None, lambda: self.record((item, 1)))

    def test_only_a_confirmed_sale(self):
        draft = services.create_draft_sale(self.customer.pk, self.staff)
        item = self.add_item(draft)
        self.refused(
            Conflict,
            "sale_not_confirmed",
            lambda: services.record_return(
                draft.pk, [ReturnLine(item.pk, 1)], None, "Sick birds", self.manager
            ),
        )
        self.assertEqual(selectors.returnable_quantity(item.pk), 0)

    def test_date_rules(self):
        self.refused(
            ValidationFailed, "date_too_early",
            lambda: self.record(date=self.sale.date - timedelta(days=1)),
        )
        self.refused(
            ValidationFailed, "date_in_future",
            lambda: self.record(date=today() + timedelta(days=1)),
        )
        self.refused(
            ValidationFailed, "date_too_old",
            lambda: self.record(date=today() - timedelta(days=8)),
        )

    def test_a_completed_batch_still_takes_returns(self):
        small = self.new_batch("B-003", 10)
        sale = services.create_draft_sale(self.customer.pk, self.staff)
        item = self.add_item(sale, 10, batch=small)
        services.confirm_sale(sale.pk, self.manager)
        farm_services.change_batch_status(small.pk, "COMPLETED", self.admin)
        services.record_return(
            sale.pk, [ReturnLine(item.pk, 2)], None, "Sick birds", self.manager
        )
        self.assertEqual(self.stock(small), (2, 2, 0))

    def test_the_same_request_key_writes_once(self):
        key = uuid.uuid4()
        first = self.record((self.one, 100), request_key=key)
        before = self.written()
        self.assertEqual(self.record((self.one, 100), request_key=key).pk, first.pk)
        self.assertEqual(self.written(), before)

    def test_only_admin_and_sales_manager(self):
        for user in (self.staff, self.accountant, self.viewer, self.farm_staff):
            self.refused(PermissionDenied, None, lambda: self.record(user=user))
        self.record(user=self.admin)

    def test_a_failure_part_way_undoes_everything(self):
        before = self.written()
        with mock.patch.object(services, "log_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.record()
        self.assertEqual(self.written(), before)

    def test_rows_are_protected(self):
        record = self.record()
        line = record.items.get()
        for call in (record.save, record.delete, line.save, line.delete):
            with self.assertRaises(ImmutableRowError):
                call()
        with self.assertRaises(IntegrityError), transaction.atomic():
            SaleReturnItem.objects.create(sale_return=record, sale_item=self.one, quantity=1)


class VoidReturnTests(ReturnTestCase):
    def void(self, record, reason="Wrong quantity", user=None):
        return services.void_return(record.pk, reason, user or self.manager)

    def test_birds_leave_again_and_history_stays(self):
        record = self.record((self.one, 10), (self.two, 5))
        voided = self.void(record)
        self.assertEqual(self.stock(), (900, 0, 900))
        self.assertEqual(self.stock(self.second), (480, 0, 480))
        self.assertEqual((voided.status, voided.void_reason), ("VOIDED", "Wrong quantity"))
        self.assertEqual(voided.voided_by, self.manager)
        self.assertEqual(selectors.returnable_quantity(self.one.pk), 100)
        self.assertEqual(selectors.return_status(self.sale.pk), "NONE")
        self.assertEqual(BirdMovement.objects.filter(type="RETURN_REVERSAL").count(), 2)
        self.assertEqual(QuarantineEvent.objects.filter(type="VOID").count(), 2)
        self.assertTrue(AuditLog.objects.filter(action="VOID", entity_id=record.pk).exists())

    def test_voids_only_its_own_return(self):
        keep = self.record((self.one, 10))
        self.void(self.record((self.one, 5)))
        self.assertEqual(self.stock(), (910, 10, 900))
        self.assertEqual(selectors.returned_quantity(self.one.pk), keep.items.get().quantity)

    def test_only_once(self):
        record = self.record()
        self.void(record)
        self.refused(Conflict, "already_voided", lambda: self.void(record))

    def test_refused_after_a_release_of_any_line(self):
        record = self.record((self.one, 10), (self.two, 5))
        line = record.items.get(sale_item=self.two)
        start = QuarantineEvent.objects.get(type="START", reference_id=line.pk)
        farm_services.release_quarantine(start.pk, 1, self.admin)
        # The first line is untouched: its void must be rolled back too.
        self.refused(Conflict, "quarantine_touched", lambda: self.void(record))
        self.assertEqual(SaleReturn.objects.get(pk=record.pk).status, "POSTED")
        self.assertEqual(self.stock(), (910, 10, 900))

    def test_refused_after_a_death_in_quarantine(self):
        record = self.record()
        start = QuarantineEvent.objects.get(type="START")
        farm_services.record_mortality(
            self.batch.pk, 1, today(), self.admin, from_quarantine_id=start.pk
        )
        self.refused(Conflict, "quarantine_touched", lambda: self.void(record))

    def test_reason_and_missing_return(self):
        record = self.record()
        self.refused(ValidationFailed, "required", lambda: self.void(record, " "))
        self.refused(
            NotFound, None, lambda: services.void_return(999999, "Wrong one", self.manager)
        )

    def test_only_admin_and_sales_manager(self):
        record = self.record()
        for user in (self.staff, self.accountant, self.viewer, self.farm_staff):
            self.refused(PermissionDenied, None, lambda: self.void(record, user=user))
        self.void(record, user=self.admin)

    def test_step_17_must_add_the_adjustment_refusal(self):
        # void_return must refuse while a POSTED adjustment is linked (§6.3).
        # Adjustments do not exist yet. When step 17 adds SaleAdjustment this
        # fails: add the refusal and its test, then delete this one.
        names = {model.__name__ for model in apps.get_app_config("sales").get_models()}
        self.assertNotIn("SaleAdjustment", names)
