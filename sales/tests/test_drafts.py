import uuid
from decimal import Decimal
from unittest import mock

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from audit.models import AuditLog
from common.admin import ReadOnlyAdmin
from common.errors import Conflict, NotFound, ValidationFailed
from sales import services
from sales.models import Sale, SaleItem
from sales.tests.testing import SalesTestCase
from users import roles
from users.services import may_view


def audit_rows(sale):
    return AuditLog.objects.filter(entity_type="SALE", entity_id=sale.pk)


class CreateDraftSaleTests(SalesTestCase):
    def create(self, user=None, **kwargs):
        kwargs.setdefault("customer_id", self.customer.pk)
        kwargs.setdefault("channel", "DIRECT")
        return services.create_draft_sale(user=user or self.staff, **kwargs)

    def test_makes_a_draft_with_nothing_on_it(self):
        sale = self.create(channel="ONLINE")
        sale.refresh_from_db()
        self.assertEqual(sale.status, "DRAFT")
        self.assertEqual(sale.customer_id, self.customer.pk)
        self.assertEqual(sale.channel, "ONLINE")
        self.assertEqual(sale.discount, Decimal("0.00"))
        self.assertIsNone(sale.date)
        self.assertIsNone(sale.confirmed_at)
        self.assertIsNone(sale.cancelled_at)
        self.assertEqual(sale.created_by, self.staff)

    def test_the_system_makes_the_number_from_the_id(self):
        first, second = self.create(), self.create()
        self.assertEqual(first.sale_number, f"S-{first.pk:06d}")
        self.assertEqual(second.sale_number, f"S-{second.pk:06d}")
        self.assertNotEqual(first.sale_number, second.sale_number)
        first.refresh_from_db()
        self.assertEqual(first.sale_number, f"S-{first.pk:06d}")

    def test_a_number_is_not_reused_after_a_rollback(self):
        with self.assertRaises(RuntimeError), mock.patch(
            "sales.services.log_event", side_effect=RuntimeError
        ):
            self.create()
        later = self.create()
        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual(later.sale_number, f"S-{later.pk:06d}")

    def test_the_two_channels_are_allowed(self):
        for channel in ("DIRECT", "ONLINE"):
            with self.subTest(channel=channel):
                self.assertEqual(self.create(channel=channel).channel, channel)

    def test_the_channel_defaults_to_direct(self):
        sale = services.create_draft_sale(self.customer.pk, self.staff)
        self.assertEqual(sale.channel, "DIRECT")

    def test_bad_channel_is_refused_and_nothing_is_written(self):
        for bad in ("RADIO", "", None, "direct", "PHONE", "WHATSAPP"):
            with self.subTest(channel=bad):
                with self.assertRaises(ValidationFailed) as caught:
                    self.create(channel=bad)
                self.assertEqual(caught.exception.code, "invalid_choice")
                self.assertEqual(caught.exception.field, "channel")
        self.assertFalse(Sale.objects.exists())
        self.assertFalse(AuditLog.objects.filter(entity_type="SALE").exists())

    def test_unknown_customer_is_not_found(self):
        with self.assertRaises(NotFound) as caught:
            self.create(customer_id=999999)
        self.assertEqual((caught.exception.entity, caught.exception.id), ("Customer", 999999))
        self.assertFalse(Sale.objects.exists())

    def test_customer_id_must_be_a_whole_number(self):
        for bad in ("1", 1.5, None, True):
            with self.subTest(customer_id=bad):
                with self.assertRaises(ValidationFailed) as caught:
                    self.create(customer_id=bad)
                self.assertEqual(caught.exception.code, "invalid_type")

    def test_audited_in_the_same_transaction(self):
        sale = self.create(channel="ONLINE")
        (row,) = audit_rows(sale)
        self.assertEqual(row.action, "CREATE")
        self.assertEqual(row.user, self.staff)
        self.assertEqual(
            row.changed_values,
            {
                "sale_number": sale.sale_number,
                "customer_id": self.customer.pk,
                "channel": "ONLINE",
            },
        )

    def test_an_audit_failure_rolls_the_sale_back(self):
        with self.assertRaises(RuntimeError), mock.patch(
            "sales.services.log_event", side_effect=RuntimeError
        ):
            self.create()
        self.assertFalse(Sale.objects.exists())

    def test_who_may_create(self):
        for user in (self.admin, self.manager, self.staff):
            with self.subTest(user=user.username):
                self.assertEqual(self.create(user=user).created_by, user)
        for user in (self.accountant, self.viewer, self.farm_staff):
            with self.subTest(user=user.username):
                before = Sale.objects.count()
                with self.assertRaises(PermissionDenied):
                    self.create(user=user)
                self.assertEqual(Sale.objects.count(), before)

    def test_the_permission_is_checked_before_anything_else(self):
        # Even a bad channel and an unknown customer give 403, not 422 or 404.
        with self.assertRaises(PermissionDenied):
            self.create(user=self.viewer, channel="RADIO", customer_id=999999)

    def test_same_request_key_gives_the_same_sale(self):
        key = uuid.uuid4()
        first = self.create(request_key=key)
        again = self.create(request_key=str(key), customer_id=self.other_customer.pk)
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual(audit_rows(first).count(), 1)
        self.assertEqual(again.customer_id, self.customer.pk)

    def test_different_request_keys_make_different_sales(self):
        first = self.create(request_key=uuid.uuid4())
        second = self.create(request_key=uuid.uuid4())
        self.assertNotEqual(first.pk, second.pk)

    def test_no_request_key_means_no_protection(self):
        self.assertNotEqual(self.create().pk, self.create().pk)

    def test_invalid_request_key_is_refused(self):
        with self.assertRaises(ValidationFailed) as caught:
            self.create(request_key="not-a-uuid")
        self.assertEqual(caught.exception.code, "invalid_request_key")


class UpdateDraftSaleTests(SalesTestCase):
    def setUp(self):
        super().setUp()
        self.sale = services.create_draft_sale(
            self.customer.pk, self.staff, "DIRECT"
        )

    def update(self, changes, user=None, sale_id=None):
        return services.update_draft_sale(
            self.sale.pk if sale_id is None else sale_id, changes, user or self.staff
        )

    def last_audit(self):
        return audit_rows(self.sale).order_by("-id").first()

    def test_change_the_customer(self):
        self.update({"customer_id": self.other_customer.pk})
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.customer_id, self.other_customer.pk)
        row = self.last_audit()
        self.assertEqual(row.action, "UPDATE")
        self.assertEqual(
            row.changed_values,
            {"customer_id": {"from": self.customer.pk, "to": self.other_customer.pk}},
        )

    def test_change_the_channel(self):
        self.update({"channel": "ONLINE"})
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.channel, "ONLINE")
        self.assertEqual(
            self.last_audit().changed_values,
            {"channel": {"from": "DIRECT", "to": "ONLINE"}},
        )
        self.update({"channel": "DIRECT"})
        self.assertEqual(self.last_audit().changed_values, {"channel": {"from": "ONLINE", "to": "DIRECT"}})

    def test_change_several_fields_at_once_with_one_audit_row(self):
        self.add_item(self.sale, 10, "100.00")  # subtotal 1,000.00
        self.update(
            {"customer_id": self.other_customer.pk, "channel": "ONLINE", "discount": Decimal("100.50")}
        )
        self.sale.refresh_from_db()
        self.assertEqual(
            (self.sale.customer_id, self.sale.channel, self.sale.discount),
            (self.other_customer.pk, "ONLINE", Decimal("100.50")),
        )
        self.assertEqual(audit_rows(self.sale).count(), 2)  # create + one update (the item is SALE_ITEM)
        self.assertEqual(
            self.last_audit().changed_values,
            {
                "customer_id": {"from": self.customer.pk, "to": self.other_customer.pk},
                "channel": {"from": "DIRECT", "to": "ONLINE"},
                "discount": {"from": "0.00", "to": "100.50"},
            },
        )

    def test_only_the_changed_fields_are_in_the_audit_diff(self):
        # The channel is sent with its current value: it is not a change.
        self.update({"channel": "DIRECT", "customer_id": self.other_customer.pk})
        self.assertEqual(
            list(self.last_audit().changed_values), ["customer_id"]
        )

    def test_returns_the_updated_sale(self):
        self.assertEqual(self.update({"channel": "ONLINE"}).channel, "ONLINE")

    def test_a_key_left_out_is_not_changed(self):
        self.update({"channel": "ONLINE"})
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.customer_id, self.customer.pk)
        self.assertEqual(self.sale.discount, Decimal("0.00"))

    def test_an_update_that_changes_nothing_is_refused(self):
        for changes in ({}, {"channel": "DIRECT"}, {"customer_id": self.customer.pk}, {"discount": Decimal("0")}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValidationFailed) as caught:
                    self.update(changes)
                self.assertEqual(caught.exception.code, "nothing_to_change")
        self.assertEqual(audit_rows(self.sale).count(), 1)  # only the create

    def test_a_key_outside_the_shape_is_refused(self):
        for key in ("status", "date", "sale_number", "created_by", "cancel_reason", "id"):
            with self.subTest(key=key):
                with self.assertRaises(ValidationFailed) as caught:
                    self.update({"channel": "ONLINE", key: "x"})
                self.assertEqual(caught.exception.code, "unknown_field")
                self.assertEqual(caught.exception.field, key)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.channel, "DIRECT")

    def test_bad_channel(self):
        with self.assertRaises(ValidationFailed) as caught:
            self.update({"channel": "RADIO"})
        self.assertEqual(caught.exception.code, "invalid_choice")

    def test_customer_must_exist(self):
        with self.assertRaises(NotFound) as caught:
            self.update({"customer_id": 999999})
        self.assertEqual(caught.exception.entity, "Customer")
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.customer_id, self.customer.pk)

    def test_customer_id_must_be_a_whole_number(self):
        for bad in ("1", None, True, 1.5):
            with self.subTest(value=bad):
                with self.assertRaises(ValidationFailed) as caught:
                    self.update({"customer_id": bad})
                self.assertEqual(caught.exception.code, "invalid_type")

    def test_unknown_sale_is_not_found(self):
        with self.assertRaises(NotFound) as caught:
            self.update({"channel": "ONLINE"}, sale_id=999999)
        self.assertEqual((caught.exception.entity, caught.exception.id), ("Sale", 999999))

    def test_only_a_draft_can_be_changed(self):
        Sale.objects.filter(pk=self.sale.pk).update(
            status="CONFIRMED", date=timezone.localdate(), confirmed_at=timezone.now()
        )
        with self.assertRaises(Conflict) as caught:
            self.update({"channel": "ONLINE"})
        self.assertEqual(caught.exception.code, "not_a_draft")
        Sale.objects.filter(pk=self.sale.pk).update(status="CANCELLED")
        with self.assertRaises(Conflict) as caught:
            self.update({"channel": "ONLINE"})
        self.assertEqual(caught.exception.code, "not_a_draft")
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.channel, "DIRECT")
        self.assertEqual(audit_rows(self.sale).count(), 1)

    # discount ----------------------------------------------------------

    def test_with_no_items_any_discount_above_zero_is_refused(self):
        # SaleItem arrives at step 11; until then the subtotal is 0.
        with self.assertRaises(ValidationFailed) as caught:
            self.update({"discount": Decimal("0.01")})
        self.assertEqual(caught.exception.code, "discount_too_large")
        self.assertEqual(caught.exception.field, "discount")

    def test_discount_up_to_the_subtotal(self):
        self.add_item(self.sale, 10, "100.00")  # subtotal 1,000.00
        self.update({"discount": Decimal("1000.00")})
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.discount, Decimal("1000.00"))
        with self.assertRaises(ValidationFailed) as caught:
            self.update({"discount": Decimal("1000.01")})
        self.assertEqual(caught.exception.code, "discount_too_large")
        self.update({"discount": Decimal("0")})  # and back to nothing
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.discount, Decimal("0.00"))

    def test_discount_input_rules(self):
        cases = {
            Decimal("-1"): "negative",
            Decimal("1.005"): "too_many_decimals",
            1.5: "invalid_type",
            "10": "invalid_type",
            None: "invalid_type",
            True: "invalid_type",
            Decimal("NaN"): "invalid_type",
        }
        self.add_item(self.sale, 10, "100.00")  # subtotal 1,000.00
        for bad, code in cases.items():
            with self.subTest(value=bad):
                with self.assertRaises(ValidationFailed) as caught:
                    self.update({"discount": bad})
                self.assertEqual(caught.exception.code, code)

    # permission, lock, rollback ------------------------------------------

    def test_who_may_update(self):
        for user, channel in ((self.admin, "ONLINE"), (self.manager, "DIRECT"), (self.staff, "ONLINE")):
            with self.subTest(user=user.username):
                self.assertEqual(self.update({"channel": channel}, user=user).channel, channel)
        for user in (self.accountant, self.viewer, self.farm_staff):
            with self.subTest(user=user.username):
                with self.assertRaises(PermissionDenied):
                    self.update({"channel": "DIRECT"}, user=user)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.channel, "ONLINE")

    def test_the_permission_is_checked_first(self):
        with self.assertRaises(PermissionDenied):
            self.update({"status": "CONFIRMED"}, user=self.viewer, sale_id=999999)

    def test_the_sale_row_is_locked(self):
        with CaptureQueriesContext(connection) as queries:
            self.update({"channel": "ONLINE"})
        locking = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
        self.assertEqual(len(locking), 1)
        self.assertIn('"sales_sale"', locking[0])

    def test_an_audit_failure_rolls_the_update_back(self):
        with self.assertRaises(RuntimeError), mock.patch(
            "sales.services.log_event", side_effect=RuntimeError
        ):
            self.update({"channel": "ONLINE"})
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.channel, "DIRECT")


class SaleModelRuleTests(SalesTestCase):
    def make(self, **fields):
        fields.setdefault("customer", self.customer)
        fields.setdefault("channel", "DIRECT")
        fields.setdefault("created_by", self.staff)
        return Sale.objects.create(**fields)

    def refused(self, **fields):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make(**fields)

    def test_discount_cannot_be_negative(self):
        self.refused(discount=Decimal("-0.01"))

    def test_a_confirmed_sale_needs_a_date_and_a_confirmation_time(self):
        self.refused(status="CONFIRMED")
        self.refused(status="CONFIRMED", date=timezone.localdate())
        self.refused(status="CONFIRMED", confirmed_at=timezone.now())
        self.make(status="CONFIRMED", date=timezone.localdate(), confirmed_at=timezone.now())

    def test_sale_number_is_unique_ignoring_case(self):
        self.make(sale_number="S-000001")
        self.refused(sale_number="s-000001")

    def test_many_sales_may_have_no_number_yet(self):
        self.make()
        self.make()

    def test_request_key_is_unique(self):
        key = uuid.uuid4()
        self.make(request_key=key)
        self.refused(request_key=key)

    def test_a_customer_with_sales_cannot_be_deleted(self):
        self.make()
        from django.db.models import ProtectedError

        with self.assertRaises(ProtectedError):
            self.customer.delete()


class SalesWiringTests(SalesTestCase):
    def test_role_permissions(self):
        def held(user):
            return {
                p
                for p in ("sales.add_sale", "sales.change_sale", "sales.view_sale", "sales.view_saleitem")
                if user.has_perm(p)
            }

        everything = {"sales.add_sale", "sales.change_sale", "sales.view_sale", "sales.view_saleitem"}
        self.assertEqual(held(self.admin), everything)
        self.assertEqual(held(self.manager), everything)
        self.assertEqual(held(self.staff), everything)
        self.assertEqual(held(self.accountant), {"sales.view_sale", "sales.view_saleitem"})
        self.assertEqual(held(self.viewer), {"sales.view_sale", "sales.view_saleitem"})
        self.assertEqual(held(self.farm_staff), set())
        for user in (self.admin, self.manager, self.staff, self.accountant, self.viewer, self.farm_staff):
            self.assertFalse(user.has_perm("sales.delete_sale"), user.username)
            self.assertFalse(user.has_perm("sales.delete_saleitem"), user.username)
            self.assertFalse(user.has_perm("sales.change_saleitem"), user.username)

    def test_who_may_look_at_sales(self):
        for user, expected in (
            (self.admin, True), (self.manager, True), (self.staff, True),
            (self.accountant, True), (self.viewer, True), (self.farm_staff, False),
        ):
            with self.subTest(user=user.username):
                self.assertEqual(may_view(user, Sale), expected)
                self.assertEqual(may_view(user, SaleItem), expected)

    def test_the_admin_site_only_looks(self):
        model_admin = admin.site._registry[Sale]
        self.assertIsInstance(model_admin, ReadOnlyAdmin)

    def test_roles_keep_their_other_permissions(self):
        self.assertTrue(self.staff.has_perm("crm.add_customer"))
        self.assertTrue(self.staff.has_perm("farm.view_batch"))
        self.assertFalse(self.staff.has_perm("farm.record_mortality"))
