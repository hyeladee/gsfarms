from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from audit.models import AuditLog
from common.errors import Conflict, NotFound, ValidationFailed
from farm import services
from farm.models import Product
from users import roles
from users.services import may_view

User = get_user_model()


class ServiceTestCase(TestCase):
    def setUp(self):
        call_command("setup_roles", stdout=StringIO())
        self.manager = self.make_user("manager", roles.FARM_MANAGER)

    def make_user(self, username, *role_names):
        user = User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="a-long-password-123",
        )
        user.groups.add(*Group.objects.filter(name__in=role_names))
        return user

    def create(self, name="Broiler", **kwargs):
        return services.create_product(name, self.manager, **kwargs)

    def update(self, product, **changes):
        return services.update_product(product.pk, changes, self.manager)

    def assert_refused(self, error, code, call, *args, **kwargs):
        rows = list(Product.objects.order_by("pk").values())
        entries = AuditLog.objects.count()
        with self.assertRaises(error) as caught:
            call(*args, **kwargs)
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(list(Product.objects.order_by("pk").values()), rows)
        self.assertEqual(AuditLog.objects.count(), entries)
        return caught.exception


class PermissionTests(ServiceTestCase):
    def test_only_admin_and_farm_manager_may_write(self):
        allowed = {roles.ADMIN, roles.FARM_MANAGER}
        existing = self.create()
        for number, role in enumerate(roles.ROLE_PERMISSIONS):
            with self.subTest(role=role):
                user = self.make_user(f"user{number}", role)
                changes = {"name": f"Renamed {number}"}
                if role in allowed:
                    services.create_product(f"Product {number}", user)
                    services.update_product(existing.pk, changes, user)
                    continue
                with self.assertLogs("users.services", "WARNING"):
                    self.assert_refused(
                        PermissionDenied,
                        None,
                        services.create_product,
                        f"Product {number}",
                        user,
                    )
                    self.assert_refused(
                        PermissionDenied,
                        None,
                        services.update_product,
                        existing.pk,
                        changes,
                        user,
                    )

    def test_who_may_view_products(self):
        for number, role in enumerate(roles.ROLE_PERMISSIONS):
            with self.subTest(role=role):
                user = self.make_user(f"viewer{number}", role)
                self.assertTrue(may_view(user, Product))


class CreateProductTests(ServiceTestCase):
    def test_cleans_saves_and_audits(self):
        product = self.create("  Broiler 6 weeks ", sku=" br-01 ")
        product.refresh_from_db()
        self.assertEqual(product.name, "Broiler 6 weeks")
        self.assertEqual(product.sku, "BR-01")
        self.assertTrue(product.is_active)
        entry = AuditLog.objects.get()
        self.assertEqual(
            (entry.action, entry.entity_type, entry.entity_id, entry.user),
            ("CREATE", "PRODUCT", product.pk, self.manager),
        )
        self.assertEqual(
            entry.changed_values,
            {"name": "Broiler 6 weeks", "sku": "BR-01", "is_active": True},
        )

    def test_sku_is_optional_and_many_products_may_have_none(self):
        for sku in (None, "", "   "):
            self.assertIsNone(self.create(sku=sku).sku)
        self.assertEqual(Product.objects.filter(sku__isnull=True).count(), 3)

    def test_two_products_may_share_a_name(self):
        self.create()
        self.create()
        self.assertEqual(Product.objects.count(), 2)

    def test_duplicate_sku_in_other_case_names_the_product(self):
        first = self.create(sku="BR-01")
        error = self.assert_refused(
            Conflict, "sku_taken", self.create, "Layer", sku="br-01"
        )
        self.assertIn(f"Broiler (product {first.pk})", error.message)

    def test_bad_input(self):
        for code, field, kwargs in (
            ("required", "name", {"name": "  "}),
            ("too_long", "name", {"name": "a" * 121}),
            ("too_long", "sku", {"sku": "A" * 41}),
            ("invalid_sku", "sku", {"sku": "BR 01"}),
            ("invalid_sku", "sku", {"sku": "BR/01"}),
            # upper() would turn this into a plain "I".
            ("invalid_sku", "sku", {"sku": "ı"}),
            ("invalid_sku", "sku", {"sku": "٠١"}),
            ("invalid_type", "sku", {"sku": 123}),
        ):
            with self.subTest(kwargs=kwargs):
                kwargs.setdefault("name", "Broiler")
                error = self.assert_refused(
                    ValidationFailed, code, services.create_product, user=self.manager, **kwargs
                )
                self.assertEqual(error.field, field)

    def test_losing_a_race_is_still_a_named_conflict(self):
        self.create(sku="BR-01")
        real = services._require_free
        calls = []

        def miss_once(*args, **kwargs):
            # The first check runs before the other request has committed.
            calls.append(1)
            if len(calls) > 1:
                real(*args, **kwargs)

        with mock.patch.object(services, "_require_free", miss_once):
            self.assert_refused(Conflict, "sku_taken", self.create, "Layer", sku="BR-01")


class UpdateProductTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.product = self.create(sku="BR-01")

    def last_entry(self):
        return AuditLog.objects.first()  # newest first

    def test_changes_only_the_keys_sent_and_audits_the_difference(self):
        self.update(self.product, name="Broiler 8 weeks", sku="br-01", is_active=True)
        self.product.refresh_from_db()
        self.assertEqual(self.product.name, "Broiler 8 weeks")
        self.assertEqual(self.product.sku, "BR-01")
        # The sku and is_active are the same, so only the name is in the difference.
        self.assertEqual(
            self.last_entry().changed_values,
            {"name": {"from": "Broiler", "to": "Broiler 8 weeks"}},
        )

    def test_sku_can_be_changed_set_and_cleared(self):
        self.update(self.product, sku="BR-02")
        self.assertEqual(Product.objects.get().sku, "BR-02")
        self.assertEqual(
            self.last_entry().changed_values["sku"], {"from": "BR-01", "to": "BR-02"}
        )
        self.update(self.product, sku=None)
        self.assertIsNone(Product.objects.get().sku)
        self.assertEqual(
            self.last_entry().changed_values["sku"], {"from": "BR-02", "to": None}
        )
        self.update(self.product, sku=" layer-1 ")
        self.assertEqual(Product.objects.get().sku, "LAYER-1")

    def test_a_product_with_no_sku_can_be_given_one_later(self):
        plain = self.create("Layer")
        self.update(plain, sku="LY-01")
        plain.refresh_from_db()
        self.assertEqual(plain.sku, "LY-01")

    def test_deactivate_and_reactivate(self):
        self.update(self.product, is_active=False)
        self.assertFalse(Product.objects.get().is_active)
        self.update(self.product, is_active=True)
        self.assertTrue(Product.objects.get().is_active)

    def test_refused(self):
        self.create("Layer", sku="LY-01")
        for error, code, changes in (
            (Conflict, "sku_taken", {"sku": "ly-01"}),
            (ValidationFailed, "invalid_sku", {"sku": "BR 02"}),
            (ValidationFailed, "nothing_to_change", {}),
            (ValidationFailed, "nothing_to_change", {"name": " Broiler "}),
            (ValidationFailed, "nothing_to_change", {"is_active": True}),
            (ValidationFailed, "unknown_field", {"created_at": None}),
            (ValidationFailed, "required", {"name": None}),
            (ValidationFailed, "required", {"is_active": None}),
            (ValidationFailed, "required", {"name": ""}),
            (ValidationFailed, "invalid_type", {"is_active": "yes"}),
            (ValidationFailed, "invalid_type", {"is_active": 1}),
        ):
            with self.subTest(changes=changes):
                self.assert_refused(error, code, self.update, self.product, **changes)

    def test_unknown_product(self):
        self.assert_refused(
            NotFound, "not_found", services.update_product, 999999, {}, self.manager
        )


class DatabaseTests(ServiceTestCase):
    """The second line of defence, for a write that skips the service."""

    def test_constraints(self):
        self.create(sku="BR-01")
        for fields in (
            {"name": ""},
            {"name": "B", "sku": ""},
            {"name": "B", "sku": "BR-01"},
            {"name": "B", "sku": "br-01"},
        ):
            with self.subTest(fields=fields):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Product.objects.create(**fields)

    def test_admin_is_read_only(self):
        boss = User.objects.create_superuser("root", "root@example.com", "pw-123456789")
        self.client.force_login(boss)
        response = self.client.get(reverse("admin:farm_product_add"))
        self.assertEqual(response.status_code, 403)
