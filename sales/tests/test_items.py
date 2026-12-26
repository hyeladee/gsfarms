from decimal import Decimal
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext

from audit.models import AuditLog
from common.errors import Conflict, NotFound, ValidationFailed
from farm import services as farm_services
from farm.models import BirdMovement
from sales import selectors, services
from sales.models import Sale, SaleItem
from sales.tests.testing import SalesTestCase

D = Decimal


class ItemTestCase(SalesTestCase):
    def setUp(self):
        super().setUp()
        self.sale = services.create_draft_sale(self.customer.pk, self.staff)

    def add(self, qty=10, price="100.00", sale=None, batch=None, user=None, product=None):
        batch = batch or self.batch
        return services.add_sale_item(
            (sale or self.sale).pk,
            (product or self.product).pk if product or batch is self.batch else batch.product_id,
            batch.pk,
            qty,
            D(price),
            user or self.staff,
        )

    def item_audit(self, item_id=None):
        rows = AuditLog.objects.filter(entity_type="SALE_ITEM")
        if item_id is not None:
            rows = rows.filter(entity_id=item_id)
        return rows.order_by("id")

    def refused(self, error, code, function, *args, **kwargs):
        with self.assertRaises(error) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class SubtotalTests(ItemTestCase):
    def test_no_items_is_zero(self):
        self.assertEqual(selectors.subtotal(self.sale.pk), D("0.00"))

    def test_fixed_figures(self):
        self.add(100, "4500.00")
        self.assertEqual(selectors.subtotal(self.sale.pk), D("450000.00"))
        self.add(3, "1234.56")
        self.assertEqual(selectors.subtotal(self.sale.pk), D("453703.68"))
        self.add(1, "0.00")  # a free line adds nothing
        self.assertEqual(selectors.subtotal(self.sale.pk), D("453703.68"))

    def test_it_is_a_decimal_with_two_places(self):
        self.add(3, "1234.56")
        total = selectors.subtotal(self.sale.pk)
        self.assertIsInstance(total, Decimal)
        self.assertEqual(str(total), "3703.68")

    def test_other_sales_do_not_count(self):
        other = services.create_draft_sale(self.customer.pk, self.staff)
        self.add(10, "100.00", sale=other)
        self.add(1, "50.00")
        self.assertEqual(selectors.subtotal(self.sale.pk), D("50.00"))
        self.assertEqual(selectors.subtotal(other.pk), D("1000.00"))

    def test_quantity_on_sale_counts_one_batch(self):
        other_batch = self.new_batch("B-002", 500)
        self.add(10)
        self.add(5)
        self.add(7, batch=other_batch)
        self.assertEqual(selectors.quantity_on_sale(self.sale.pk, self.batch.pk), 15)
        self.assertEqual(selectors.quantity_on_sale(self.sale.pk, other_batch.pk), 7)


class AddSaleItemTests(ItemTestCase):
    def test_adds_a_line(self):
        item = self.add(100, "4500.00")
        item.refresh_from_db()
        self.assertEqual(
            (item.sale_id, item.product_id, item.batch_id, item.quantity, item.unit_price),
            (self.sale.pk, self.product.pk, self.batch.pk, 100, D("4500.00")),
        )

    def test_audited_in_the_same_transaction(self):
        item = self.add(100, "4500.00")
        (row,) = self.item_audit(item.pk)
        self.assertEqual((row.action, row.user), ("CREATE", self.staff))
        self.assertEqual(
            row.changed_values,
            {
                "sale_id": self.sale.pk,
                "product_id": self.product.pk,
                "batch_id": self.batch.pk,
                "quantity": 100,
                "unit_price": "4500.00",
            },
        )

    def test_a_price_of_zero_is_allowed(self):
        self.assertEqual(self.add(1, "0.00").unit_price, D("0.00"))

    def test_the_same_batch_may_be_added_twice(self):
        self.add(300)
        self.add(300)
        self.assertEqual(self.sale.items.count(), 2)

    # stock ---------------------------------------------------------------

    def test_more_than_available_is_refused(self):
        error = self.refused(Conflict, "insufficient_stock", self.add, 1001)
        self.assertIn("1000", error.message)
        self.assertFalse(SaleItem.objects.exists())
        self.assertFalse(self.item_audit().exists())

    def test_exactly_the_available_birds_is_allowed(self):
        self.add(1000)

    def test_quarantined_birds_are_not_available(self):
        farm_services.quarantine_stock(self.batch.pk, 20, "check", self.admin)
        self.refused(Conflict, "insufficient_stock", self.add, 981)
        self.add(980)

    def test_the_sales_lines_for_the_batch_are_added_together(self):
        self.add(600)
        self.refused(Conflict, "insufficient_stock", self.add, 401)
        self.add(400)
        self.refused(Conflict, "insufficient_stock", self.add, 1)
        self.assertEqual(self.sale.items.count(), 2)

    def test_lines_of_another_batch_do_not_count(self):
        other = self.new_batch("B-002", 500)
        self.add(1000)
        self.add(500, batch=other)

    def test_other_drafts_do_not_reserve_birds(self):
        other = services.create_draft_sale(self.customer.pk, self.staff)
        self.add(1000, sale=other)
        self.add(1000)

    # product and batch ---------------------------------------------------

    def test_unknown_product_and_batch_are_not_found(self):
        with self.assertRaises(NotFound) as caught:
            services.add_sale_item(self.sale.pk, 999999, self.batch.pk, 1, D("1"), self.staff)
        self.assertEqual((caught.exception.entity, caught.exception.id), ("Product", 999999))
        with self.assertRaises(NotFound) as caught:
            services.add_sale_item(self.sale.pk, self.product.pk, 999999, 1, D("1"), self.staff)
        self.assertEqual((caught.exception.entity, caught.exception.id), ("Batch", 999999))

    def test_an_inactive_product_is_refused(self):
        farm_services.update_product(self.product.pk, {"is_active": False}, self.admin)
        self.refused(Conflict, "product_not_active", self.add)

    def test_only_an_active_batch_can_be_sold_from(self):
        planned = self.new_batch("B-PLAN", 100, status="PLANNED")
        cancelled = self.new_batch("B-CAN", 100)
        farm_services.change_batch_status(cancelled.pk, "CANCELLED", self.admin)
        completed = self.new_batch("B-DONE", 100)
        farm_services.adjust_stock(completed.pk, -100, "all gone", self.admin)
        farm_services.change_batch_status(completed.pk, "COMPLETED", self.admin)
        for batch in (planned, cancelled, completed):
            with self.subTest(status=batch.status):
                self.refused(Conflict, "batch_not_active", self.add, 1, batch=batch)
        self.assertFalse(SaleItem.objects.exists())

    def test_the_batch_must_belong_to_the_product(self):
        other_product = farm_services.create_product("Layer", self.admin, sku="LY-01")
        error = self.refused(
            ValidationFailed,
            "batch_product_mismatch",
            services.add_sale_item,
            self.sale.pk, other_product.pk, self.batch.pk, 1, D("1"), self.staff,
        )
        self.assertEqual(error.field, "batch_id")

    # input ---------------------------------------------------------------

    def test_ids_must_be_whole_numbers(self):
        for field, args in (
            ("product_id", ("1", self.batch.pk)),
            ("product_id", (True, self.batch.pk)),
            ("batch_id", (self.product.pk, 1.5)),
            ("batch_id", (self.product.pk, None)),
        ):
            with self.subTest(args=args):
                error = self.refused(
                    ValidationFailed, "invalid_type", services.add_sale_item,
                    self.sale.pk, args[0], args[1], 1, D("1"), self.staff,
                )
                self.assertEqual(error.field, field)

    def test_quantity_rules(self):
        for bad, code in ((0, "out_of_range"), (-1, "out_of_range"), (1_000_001, "out_of_range"), (1.0, "invalid_type"), (True, "invalid_type")):
            with self.subTest(qty=bad):
                self.refused(
                    ValidationFailed, code, services.add_sale_item,
                    self.sale.pk, self.product.pk, self.batch.pk, bad, D("1"), self.staff,
                )

    def test_price_rules(self):
        for bad, code in ((D("-0.01"), "negative"), (D("1.005"), "too_many_decimals"), (1.5, "invalid_type"), ("10", "invalid_type"), (None, "invalid_type")):
            with self.subTest(price=bad):
                self.refused(
                    ValidationFailed, code, services.add_sale_item,
                    self.sale.pk, self.product.pk, self.batch.pk, 1, bad, self.staff,
                )

    def test_sale_must_exist_and_be_a_draft(self):
        with self.assertRaises(NotFound) as caught:
            services.add_sale_item(999999, self.product.pk, self.batch.pk, 1, D("1"), self.staff)
        self.assertEqual(caught.exception.entity, "Sale")
        for status in ("CONFIRMED", "CANCELLED"):
            with self.subTest(status=status):
                Sale.objects.filter(pk=self.sale.pk).update(
                    status=status, date="2026-01-01", confirmed_at="2026-01-01T00:00:00Z"
                )
                self.refused(Conflict, "not_a_draft", self.add)
        self.assertFalse(SaleItem.objects.exists())

    # permission, lock, rollback ------------------------------------------

    def test_who_may_add(self):
        for user in (self.admin, self.manager, self.staff):
            with self.subTest(user=user.username):
                self.add(1, user=user)
        for user in (self.accountant, self.viewer, self.farm_staff):
            with self.subTest(user=user.username):
                with self.assertRaises(PermissionDenied):
                    self.add(1, user=user)
        self.assertEqual(SaleItem.objects.count(), 3)

    def test_the_permission_is_checked_first(self):
        with self.assertRaises(PermissionDenied):
            services.add_sale_item(999999, 999999, 999999, 0, "x", self.viewer)

    def test_the_sale_row_is_locked(self):
        with CaptureQueriesContext(connection) as queries:
            self.add()
        locking = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
        self.assertEqual(len(locking), 1)
        self.assertIn('"sales_sale"', locking[0])

    def test_an_audit_failure_rolls_the_line_back(self):
        with self.assertRaises(RuntimeError), mock.patch(
            "sales.services.log_event", side_effect=RuntimeError
        ):
            self.add()
        self.assertFalse(SaleItem.objects.exists())

    def test_no_stock_moves(self):
        before = BirdMovement.objects.count()
        self.add(500)
        self.assertEqual(BirdMovement.objects.count(), before)


class UpdateSaleItemTests(ItemTestCase):
    def setUp(self):
        super().setUp()
        self.item = self.add(100, "100.00")

    def update(self, changes, user=None, sale=None, item=None):
        return services.update_sale_item(
            (sale or self.sale).pk, (item or self.item).pk, changes, user or self.staff
        )

    def test_change_the_quantity(self):
        self.update({"quantity": 150})
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 150)
        self.assertEqual(
            self.item_audit(self.item.pk).last().changed_values,
            {"quantity": {"from": 100, "to": 150}},
        )

    def test_change_the_price(self):
        self.update({"unit_price": D("120.50")})
        self.item.refresh_from_db()
        self.assertEqual(self.item.unit_price, D("120.50"))
        row = self.item_audit(self.item.pk).last()
        self.assertEqual((row.action, row.changed_values), ("UPDATE", {"unit_price": {"from": "100.00", "to": "120.50"}}))

    def test_change_both_with_one_audit_row(self):
        self.update({"quantity": 80, "unit_price": D("90.00")})
        self.assertEqual(self.item_audit(self.item.pk).count(), 2)  # create + one update
        self.assertEqual(selectors.subtotal(self.sale.pk), D("7200.00"))

    def test_returns_the_item(self):
        self.assertEqual(self.update({"quantity": 5}).quantity, 5)

    def test_an_update_that_changes_nothing_is_refused(self):
        for changes in ({}, {"quantity": 100}, {"unit_price": D("100")}, {"quantity": 100, "unit_price": D("100.00")}):
            with self.subTest(changes=changes):
                self.refused(ValidationFailed, "nothing_to_change", self.update, changes)
        self.assertEqual(self.item_audit(self.item.pk).count(), 1)

    def test_only_quantity_and_price_can_change(self):
        for key in ("product_id", "batch_id", "sale_id", "id", "created_at"):
            with self.subTest(key=key):
                error = self.refused(ValidationFailed, "unknown_field", self.update, {"quantity": 5, key: 1})
                self.assertEqual(error.field, key)
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 100)

    def test_value_rules(self):
        for changes, code in (
            ({"quantity": 0}, "out_of_range"),
            ({"quantity": 1_000_001}, "out_of_range"),
            ({"quantity": 1.5}, "invalid_type"),
            ({"unit_price": D("-1")}, "negative"),
            ({"unit_price": D("1.005")}, "too_many_decimals"),
            ({"unit_price": 10.5}, "invalid_type"),
        ):
            with self.subTest(changes=changes):
                self.refused(ValidationFailed, code, self.update, changes)

    # stock ---------------------------------------------------------------

    def test_asking_for_more_birds_checks_the_stock(self):
        self.update({"quantity": 1000})
        self.refused(Conflict, "insufficient_stock", self.update, {"quantity": 1001})
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 1000)

    def test_other_lines_of_the_same_batch_count(self):
        self.add(400)  # 500 now on the sale
        self.update({"quantity": 600})
        self.refused(Conflict, "insufficient_stock", self.update, {"quantity": 601})

    def test_lowering_a_line_is_checked_too(self):
        self.update({"quantity": 600})
        farm_services.adjust_stock(self.batch.pk, -700, "recount", self.admin)  # 300 left
        error = self.refused(Conflict, "insufficient_stock", self.update, {"quantity": 500})
        self.assertIn("300", error.message)
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 600)
        self.update({"quantity": 300})  # down to what is available
        self.refused(Conflict, "insufficient_stock", self.update, {"quantity": 301})

    def test_a_lowered_line_counts_the_other_lines_of_the_batch(self):
        other = self.add(400)  # 500 on the sale
        farm_services.adjust_stock(self.batch.pk, -550, "recount", self.admin)  # 450 left
        self.refused(Conflict, "insufficient_stock", self.update, {"quantity": 60})  # 460 in all
        self.update({"quantity": 50})  # 450 in all
        self.assertEqual(other.quantity, 400)

    def test_a_line_can_always_be_removed_when_the_stock_is_gone(self):
        farm_services.adjust_stock(self.batch.pk, -1000, "all gone", self.admin)
        self.refused(Conflict, "insufficient_stock", self.update, {"quantity": 1})
        services.remove_sale_item(self.sale.pk, self.item.pk, self.staff)
        self.assertFalse(SaleItem.objects.exists())

    def test_a_price_change_needs_no_stock(self):
        farm_services.adjust_stock(self.batch.pk, -950, "recount", self.admin)  # 50 left, line asks 100
        self.update({"unit_price": D("1.00")})
        self.item.refresh_from_db()
        self.assertEqual((self.item.quantity, self.item.unit_price), (100, D("1.00")))

    # discount ------------------------------------------------------------

    def test_the_discount_must_still_fit_the_subtotal(self):
        services.update_draft_sale(self.sale.pk, {"discount": D("8000.00")}, self.staff)  # subtotal 10,000
        self.update({"unit_price": D("80.00")})  # subtotal 8,000: fits exactly
        error = self.refused(Conflict, "discount_would_exceed_subtotal", self.update, {"unit_price": D("79.99")})
        self.assertIn("discount", error.message)
        self.refused(Conflict, "discount_would_exceed_subtotal", self.update, {"quantity": 99})
        self.item.refresh_from_db()
        self.assertEqual((self.item.quantity, self.item.unit_price), (100, D("80.00")))

    # which sale, which state ---------------------------------------------

    def test_the_item_must_belong_to_the_sale(self):
        other = services.create_draft_sale(self.customer.pk, self.staff)
        with self.assertRaises(NotFound) as caught:
            self.update({"quantity": 5}, sale=other)
        self.assertEqual((caught.exception.entity, caught.exception.id), ("Sale item", self.item.pk))
        with self.assertRaises(NotFound):
            services.update_sale_item(self.sale.pk, 999999, {"quantity": 5}, self.staff)
        with self.assertRaises(NotFound) as caught:
            services.update_sale_item(999999, self.item.pk, {"quantity": 5}, self.staff)
        self.assertEqual(caught.exception.entity, "Sale")

    def test_only_a_draft_sale_can_be_changed(self):
        Sale.objects.filter(pk=self.sale.pk).update(
            status="CONFIRMED", date="2026-01-01", confirmed_at="2026-01-01T00:00:00Z"
        )
        self.refused(Conflict, "not_a_draft", self.update, {"quantity": 5})

    # permission, lock, rollback ------------------------------------------

    def test_who_may_update(self):
        for user, qty in ((self.admin, 90), (self.manager, 80), (self.staff, 70)):
            with self.subTest(user=user.username):
                self.assertEqual(self.update({"quantity": qty}, user=user).quantity, qty)
        for user in (self.accountant, self.viewer, self.farm_staff):
            with self.subTest(user=user.username):
                with self.assertRaises(PermissionDenied):
                    self.update({"quantity": 5}, user=user)

    def test_the_sale_row_is_locked(self):
        with CaptureQueriesContext(connection) as queries:
            self.update({"quantity": 5})
        locking = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
        self.assertEqual(len(locking), 1)
        self.assertIn('"sales_sale"', locking[0])

    def test_an_audit_failure_rolls_the_update_back(self):
        with self.assertRaises(RuntimeError), mock.patch(
            "sales.services.log_event", side_effect=RuntimeError
        ):
            self.update({"quantity": 5})
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 100)


class RemoveSaleItemTests(ItemTestCase):
    def setUp(self):
        super().setUp()
        self.item = self.add(10, "500.00")
        self.second = self.add(10, "500.00")

    def remove(self, item=None, user=None, sale=None):
        return services.remove_sale_item(
            (sale or self.sale).pk, (item or self.item).pk, user or self.staff
        )

    def test_removes_the_line_and_returns_the_sale(self):
        result = self.remove()
        self.assertEqual(result.pk, self.sale.pk)
        self.assertFalse(SaleItem.objects.filter(pk=self.item.pk).exists())
        self.assertTrue(SaleItem.objects.filter(pk=self.second.pk).exists())
        self.assertEqual(selectors.subtotal(self.sale.pk), D("5000.00"))

    def test_audited_with_what_was_removed(self):
        item_id = self.item.pk
        self.remove()
        row = self.item_audit(item_id).last()
        self.assertEqual((row.action, row.entity_id, row.user), ("DELETE", item_id, self.staff))
        self.assertEqual(
            row.changed_values,
            {
                "sale_id": self.sale.pk,
                "product_id": self.product.pk,
                "batch_id": self.batch.pk,
                "quantity": 10,
                "unit_price": "500.00",
            },
        )

    def test_it_is_the_only_delete_and_touches_no_stock(self):
        before = BirdMovement.objects.count()
        self.remove()
        self.assertEqual(BirdMovement.objects.count(), before)

    def test_the_discount_must_still_fit_the_subtotal(self):
        services.update_draft_sale(self.sale.pk, {"discount": D("6000.00")}, self.staff)  # subtotal 10,000
        error = self.refused(Conflict, "discount_would_exceed_subtotal", self.remove)
        self.assertIn("discount", error.message)
        self.assertTrue(SaleItem.objects.filter(pk=self.item.pk).exists())
        self.assertFalse(self.item_audit(self.item.pk).filter(action="DELETE").exists())
        services.update_draft_sale(self.sale.pk, {"discount": D("5000.00")}, self.staff)
        self.remove()

    def test_the_last_line_can_go_when_there_is_no_discount(self):
        self.remove()
        self.remove(item=self.second)
        self.assertEqual(selectors.subtotal(self.sale.pk), D("0.00"))

    def test_the_item_must_belong_to_the_sale(self):
        other = services.create_draft_sale(self.customer.pk, self.staff)
        with self.assertRaises(NotFound) as caught:
            self.remove(sale=other)
        self.assertEqual(caught.exception.entity, "Sale item")
        with self.assertRaises(NotFound):
            services.remove_sale_item(self.sale.pk, 999999, self.staff)
        with self.assertRaises(NotFound) as caught:
            services.remove_sale_item(999999, self.item.pk, self.staff)
        self.assertEqual(caught.exception.entity, "Sale")
        self.assertEqual(SaleItem.objects.count(), 2)

    def test_only_a_draft_sale_can_be_changed(self):
        Sale.objects.filter(pk=self.sale.pk).update(
            status="CANCELLED", cancelled_at="2026-01-01T00:00:00Z"
        )
        self.refused(Conflict, "not_a_draft", self.remove)
        self.assertEqual(SaleItem.objects.count(), 2)

    def test_who_may_remove(self):
        for user in (self.accountant, self.viewer, self.farm_staff):
            with self.subTest(user=user.username):
                with self.assertRaises(PermissionDenied):
                    self.remove(user=user)
        self.remove(user=self.manager)
        self.remove(item=self.second, user=self.admin)
        self.assertEqual(SaleItem.objects.count(), 0)

    def test_the_sale_row_is_locked(self):
        with CaptureQueriesContext(connection) as queries:
            self.remove()
        locking = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
        self.assertEqual(len(locking), 1)
        self.assertIn('"sales_sale"', locking[0])

    def test_an_audit_failure_keeps_the_line(self):
        with self.assertRaises(RuntimeError), mock.patch(
            "sales.services.log_event", side_effect=RuntimeError
        ):
            self.remove()
        self.assertTrue(SaleItem.objects.filter(pk=self.item.pk).exists())


class SaleItemRuleTests(ItemTestCase):
    def make(self, **fields):
        fields.setdefault("sale", self.sale)
        fields.setdefault("product", self.product)
        fields.setdefault("batch", self.batch)
        fields.setdefault("quantity", 1)
        fields.setdefault("unit_price", D("1.00"))
        return SaleItem.objects.create(**fields)

    def refused(self, **fields):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make(**fields)

    def test_quantity_range(self):
        self.refused(quantity=0)
        self.refused(quantity=1_000_001)
        self.make(quantity=1_000_000)

    def test_price_cannot_be_negative(self):
        self.refused(unit_price=D("-0.01"))
        self.make(unit_price=D("0.00"))

    def test_a_sale_with_items_cannot_be_deleted(self):
        from django.db.models import ProtectedError

        self.make()
        with self.assertRaises(ProtectedError):
            self.sale.delete()

    def test_a_batch_or_product_with_sale_items_cannot_be_deleted(self):
        from django.db.models import ProtectedError

        self.make()
        for record in (self.batch, self.product):
            with self.assertRaises(ProtectedError):
                record.delete()
