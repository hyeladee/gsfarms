from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from audit.models import AuditLog
from common.errors import Conflict, NotFound, ValidationFailed
from common.validators import clean_phone
from crm import services
from crm.models import Customer
from crm.shapes import CustomerData
from users import roles

User = get_user_model()


class PhoneTests(SimpleTestCase):
    def test_every_way_of_typing_one_number_gives_one_form(self):
        for typed in (
            "08012345678",
            "0801 234-5678",
            "0801.234.5678",
            "+2348012345678",
            "+234 (0)801 234 5678",
            "(+234) 801 234 5678",
            "00234 801 234 5678",
            "2348012345678",
            "23408012345678",
            "0801 234 5678",
        ):
            with self.subTest(typed=typed):
                self.assertEqual(clean_phone(typed), "+2348012345678")

    def test_foreign_number(self):
        self.assertEqual(clean_phone("+44 20 7946 0958"), "+442079460958")

    def test_blank_is_no_number(self):
        for typed in (None, "", "   "):
            self.assertEqual(clean_phone(typed), "")

    def test_refused(self):
        for typed in (
            "8012345678",  # which country?
            "0801234567a",
            "0801+2345678",
            "+0801 234 5678",
            "+1234567",  # 7 digits
            "+1234567890123456",  # 16 digits
            "()",
            "٠٨٠١٢٣٤٥٦٧",
        ):
            with self.subTest(typed=typed):
                with self.assertRaises(ValidationFailed) as caught:
                    clean_phone(typed)
                self.assertEqual(caught.exception.field, "phone")


class ServiceTestCase(TestCase):
    def setUp(self):
        call_command("setup_roles", stdout=StringIO())
        self.seller = self.make_user("seller", roles.SALES_STAFF)

    def make_user(self, username, *role_names):
        user = User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="a-long-password-123",
        )
        user.groups.add(*Group.objects.filter(name__in=role_names))
        return user

    def create(self, **fields):
        fields.setdefault("name", "Ada Obi")
        return services.create_customer(CustomerData(**fields), self.seller)

    def update(self, customer, **changes):
        return services.update_customer(customer.pk, changes, self.seller)

    def assert_refused(self, error, code, call, *args, **kwargs):
        rows = list(Customer.objects.order_by("pk").values())
        entries = AuditLog.objects.count()
        with self.assertRaises(error) as caught:
            call(*args, **kwargs)
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(list(Customer.objects.order_by("pk").values()), rows)
        self.assertEqual(AuditLog.objects.count(), entries)
        return caught.exception


class PermissionTests(ServiceTestCase):
    def test_only_admin_and_sales_roles_may_write(self):
        allowed = {roles.ADMIN, roles.SALES_MANAGER, roles.SALES_STAFF}
        existing = self.create()
        for number, role in enumerate(roles.ROLE_PERMISSIONS):
            with self.subTest(role=role):
                user = self.make_user(f"user{number}", role)
                data = CustomerData(name=f"Customer {number}")
                changes = {"name": f"Renamed {number}"}
                if role in allowed:
                    services.create_customer(data, user)
                    services.update_customer(existing.pk, changes, user)
                    continue
                with self.assertLogs("users.services", "WARNING"):
                    self.assert_refused(
                        PermissionDenied, None, services.create_customer, data, user
                    )
                    self.assert_refused(
                        PermissionDenied,
                        None,
                        services.update_customer,
                        existing.pk,
                        changes,
                        user,
                    )


class CreateCustomerTests(ServiceTestCase):
    def test_cleans_saves_and_audits(self):
        customer = self.create(
            name="  Ada Obi ", phone="0801 234 5678", email=" Ada@Example.COM "
        )
        customer.refresh_from_db()
        self.assertEqual(customer.name, "Ada Obi")
        self.assertEqual(customer.phone, "+2348012345678")
        self.assertEqual(customer.email, "Ada@example.com")
        self.assertIsNone(customer.user_account)
        entry = AuditLog.objects.get()
        self.assertEqual(
            (entry.action, entry.entity_type, entry.entity_id, entry.user),
            ("CREATE", "CUSTOMER", customer.pk, self.seller),
        )
        self.assertEqual(entry.changed_values["phone"], "+2348012345678")

    def test_many_customers_may_have_no_phone_or_email(self):
        first = self.create(phone="", email="  ")
        self.create()
        self.assertIsNone(first.phone)
        self.assertIsNone(first.email)
        self.assertEqual(Customer.objects.count(), 2)

    def test_two_customers_may_share_a_name(self):
        self.create()
        self.create()
        self.assertEqual(Customer.objects.count(), 2)

    def test_duplicate_phone_typed_another_way_names_the_customer(self):
        first = self.create(phone="+2348012345678")
        error = self.assert_refused(
            Conflict, "phone_taken", self.create, name="Bola", phone="0801 234 5678"
        )
        self.assertIn(f"Ada Obi (customer {first.pk})", error.message)

    def test_duplicate_email_in_other_case(self):
        self.create(email="ada@example.com")
        self.assert_refused(
            Conflict, "email_taken", self.create, email="ADA@example.com"
        )

    def test_bad_input(self):
        for code, fields in (
            ("required", {"name": "  "}),
            ("too_long", {"name": "a" * 121}),
            ("too_long", {"notes": "a" * 2001}),
            ("invalid_phone", {"phone": "12345"}),
            ("invalid_email", {"email": "ada"}),
        ):
            with self.subTest(fields=fields):
                self.assert_refused(ValidationFailed, code, self.create, **fields)

    def test_losing_a_race_is_still_a_named_conflict(self):
        self.create(phone="08012345678")
        real = services._require_free
        calls = []

        def miss_once(*args, **kwargs):
            # The first check runs before the other request has committed.
            calls.append(1)
            if len(calls) > 1:
                real(*args, **kwargs)

        with mock.patch.object(services, "_require_free", miss_once):
            self.assert_refused(
                Conflict, "phone_taken", self.create, phone="08012345678"
            )


class UpdateCustomerTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.customer = self.create(phone="08012345678", email="ada@example.com")

    def last_entry(self):
        return AuditLog.objects.first()  # newest first

    def test_changes_only_the_keys_sent_and_audits_the_difference(self):
        before = self.customer.updated_at
        self.update(self.customer, name="Ada Eze", phone="0801 234 5678")
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.name, "Ada Eze")
        self.assertEqual(self.customer.email, "ada@example.com")
        self.assertGreater(self.customer.updated_at, before)
        # The phone was the same number, so it is not in the difference.
        self.assertEqual(
            self.last_entry().changed_values,
            {"name": {"from": "Ada Obi", "to": "Ada Eze"}},
        )

    def test_none_or_blank_clears_phone_and_email(self):
        self.update(self.customer, phone=None, email="")
        self.customer.refresh_from_db()
        self.assertIsNone(self.customer.phone)
        self.assertIsNone(self.customer.email)
        self.assertEqual(
            self.last_entry().changed_values["phone"],
            {"from": "+2348012345678", "to": None},
        )

    def test_may_change_only_the_case_of_its_own_email(self):
        self.update(self.customer, email="Ada@example.com")
        self.assertEqual(Customer.objects.get().email, "Ada@example.com")

    def test_refused(self):
        self.create(name="Bola", phone="08099999999", email="bola@example.com")
        for error, code, changes in (
            (Conflict, "phone_taken", {"phone": "+234 809 999 9999"}),
            (Conflict, "email_taken", {"email": "BOLA@example.com"}),
            (ValidationFailed, "nothing_to_change", {}),
            (ValidationFailed, "nothing_to_change", {"name": " Ada Obi "}),
            (ValidationFailed, "unknown_field", {"user_account": None}),
            (ValidationFailed, "required", {"name": None}),
            (ValidationFailed, "required", {"notes": None}),
            (ValidationFailed, "required", {"name": ""}),
        ):
            with self.subTest(changes=changes):
                self.assert_refused(
                    error, code, self.update, self.customer, **changes
                )

    def test_unknown_customer(self):
        self.assert_refused(
            NotFound, "not_found", services.update_customer, 999999, {}, self.seller
        )


class DatabaseTests(ServiceTestCase):
    """The second line of defence, for a write that skips the service."""

    def test_constraints(self):
        self.create(phone="08012345678", email="ada@example.com")
        for fields in (
            {"name": ""},
            {"name": "B", "phone": ""},
            {"name": "B", "email": ""},
            {"name": "B", "phone": "+2348012345678"},
            {"name": "B", "email": "ADA@example.com"},
        ):
            with self.subTest(fields=fields):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Customer.objects.create(**fields)

    def test_admin_is_read_only(self):
        boss = User.objects.create_superuser("root", "root@example.com", "pw-123456789")
        self.client.force_login(boss)
        response = self.client.get(reverse("admin:crm_customer_add"))
        self.assertEqual(response.status_code, 403)
