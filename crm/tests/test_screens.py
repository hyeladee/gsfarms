"""The customer screens (architecture doc §1.2.2, step 26b)."""

from decimal import Decimal
from io import StringIO

from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from audit.models import AuditLog
from crm.models import Customer
from sales.services import record_opening_balance
from users.models import User


def make(username, role):
    user = User.objects.create_user(
        username=username, email=f"{username}@example.com", password="a-long-password-123"
    )
    user.groups.add(Group.objects.get(name=role))
    return user


class CustomerScreenCase(TestCase):
    def setUp(self):
        call_command("setup_roles", stdout=StringIO())
        self.admin = make("admin", "Admin")
        self.sales = make("salesstaff", "Sales Staff")
        self.viewer = make("viewer", "Viewer")
        self.farm = make("farmstaff", "Farm Staff")
        self.ada = Customer.objects.create(name="Ada Okafor", phone="+2348012345678", email="ada@farm.com")

    def login(self, user):
        self.client.force_login(user)


class WhoMayOpenWhatTests(CustomerScreenCase):
    def urls(self):
        return {
            "list": reverse("crm:customer_list"),
            "detail": reverse("crm:customer_detail", args=[self.ada.pk]),
            "new": reverse("crm:customer_new"),
            "edit": reverse("crm:customer_edit", args=[self.ada.pk]),
        }

    def test_a_visitor_is_sent_to_sign_in_on_every_page(self):
        for name, url in self.urls().items():
            with self.subTest(page=name):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/users/login", response["Location"])

    def test_who_gets_which_page(self):
        expected = {
            "Admin": {"list": 200, "detail": 200, "new": 200, "edit": 200},
            "Sales Staff": {"list": 200, "detail": 200, "new": 200, "edit": 200},
            "Viewer": {"list": 200, "detail": 200, "new": 403, "edit": 403},
            "Farm Staff": {"list": 403, "detail": 403, "new": 403, "edit": 403},
        }
        users = {"Admin": self.admin, "Sales Staff": self.sales, "Viewer": self.viewer, "Farm Staff": self.farm}
        for role, pages in expected.items():
            self.login(users[role])
            for name, url in self.urls().items():
                with self.subTest(role=role, page=name):
                    self.assertEqual(self.client.get(url).status_code, pages[name])

    def test_a_post_without_the_permission_changes_nothing(self):
        self.login(self.viewer)
        before = Customer.objects.count()
        self.assertEqual(self.client.post(reverse("crm:customer_new"), {"name": "Zed"}).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("crm:customer_edit", args=[self.ada.pk]), {"name": "Zed"}).status_code, 403
        )
        self.assertEqual(Customer.objects.count(), before)
        self.ada.refresh_from_db()
        self.assertEqual(self.ada.name, "Ada Okafor")

    def test_the_edit_and_new_buttons_show_only_to_those_who_may_use_them(self):
        self.login(self.viewer)
        self.assertNotContains(self.client.get(self.urls()["list"]), "New customer")
        self.assertNotContains(self.client.get(self.urls()["detail"]), ">Edit<")
        self.login(self.sales)
        self.assertContains(self.client.get(self.urls()["list"]), "New customer")
        self.assertContains(self.client.get(self.urls()["detail"]), ">Edit<")

    def test_the_menu_shows_customers_only_to_those_who_may_open_them(self):
        self.login(self.sales)
        self.assertContains(self.client.get("/"), 'href="/customers/"')
        self.login(self.farm)
        self.assertNotContains(self.client.get("/"), 'href="/customers/"')


class ListTests(CustomerScreenCase):
    def test_it_shows_each_customer_with_what_is_owed(self):
        bola = Customer.objects.create(name="Bola")
        record_opening_balance(bola.pk, Decimal("120000.00"), "Excel balance", self.admin)
        self.login(self.viewer)
        response = self.client.get(reverse("crm:customer_list"))
        self.assertContains(response, "Ada Okafor")
        self.assertContains(response, "Bola")
        self.assertContains(response, "Owes ₦120,000.00")
        self.assertContains(response, "Nothing owed", count=1)

    def test_search_narrows_the_list_and_keeps_the_words_in_the_box(self):
        Customer.objects.create(name="Bola")
        self.login(self.viewer)
        response = self.client.get(reverse("crm:customer_list"), {"q": "okaf"})
        self.assertContains(response, "Ada Okafor")
        self.assertNotContains(response, "Bola")
        self.assertContains(response, 'value="okaf"')
        self.assertContains(response, "1 customer matching")

    def test_a_search_with_no_match_says_so(self):
        self.login(self.viewer)
        response = self.client.get(reverse("crm:customer_list"), {"q": "zzz"})
        self.assertContains(response, 'No customer matches "zzz"')

    def test_the_list_is_paged_and_the_links_keep_the_search(self):
        for n in range(60):
            Customer.objects.create(name=f"Farmer {n:03d}")
        self.login(self.viewer)
        first = self.client.get(reverse("crm:customer_list"), {"q": "Farmer"})
        self.assertContains(first, "60 customers matching")
        self.assertContains(first, "Page 1 of 2")
        self.assertContains(first, "?q=Farmer&amp;page=2")
        self.assertNotContains(first, "Previous")
        second = self.client.get(reverse("crm:customer_list"), {"q": "Farmer", "page": "2"})
        self.assertContains(second, "Farmer 059")
        self.assertNotContains(second, "Farmer 000")
        self.assertContains(second, "Previous")
        self.assertNotContains(second, "Next")

    def test_a_page_number_that_is_not_a_number_shows_the_first_page(self):
        self.login(self.viewer)
        for page in ("abc", "", "0", "-1", "999"):
            with self.subTest(page=page):
                self.assertEqual(self.client.get(reverse("crm:customer_list"), {"page": page}).status_code, 200)

    def test_an_empty_system_says_there_are_no_customers(self):
        Customer.objects.all().delete()
        self.login(self.viewer)
        self.assertContains(self.client.get(reverse("crm:customer_list")), "There are no customers yet")

    def test_a_name_with_markup_is_shown_as_text(self):
        Customer.objects.create(name="<script>alert(1)</script>")
        self.login(self.viewer)
        response = self.client.get(reverse("crm:customer_list"))
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;")


class DetailTests(CustomerScreenCase):
    def test_it_shows_contact_details_and_the_money_figures(self):
        record_opening_balance(self.ada.pk, Decimal("120000.00"), "Excel balance", self.admin)
        self.login(self.viewer)
        response = self.client.get(reverse("crm:customer_detail", args=[self.ada.pk]))
        self.assertContains(response, "Ada Okafor")
        self.assertContains(response, "+2348012345678")
        self.assertContains(response, "ada@farm.com")
        self.assertContains(response, "Owes ₦120,000.00")
        self.assertContains(response, "₦0.00 of ₦120,000.00 paid")

    def test_missing_contact_details_say_none(self):
        bare = Customer.objects.create(name="Bare")
        self.login(self.viewer)
        response = self.client.get(reverse("crm:customer_detail", args=[bare.pk]))
        self.assertContains(response, "Nothing owed")
        self.assertContains(response, "none")

    def test_typed_markup_in_the_address_and_notes_is_shown_as_text(self):
        tricky = Customer.objects.create(name="Tricky", address="<b>1</b> Road\nSecond line", notes="<script>x</script>")
        self.login(self.viewer)
        response = self.client.get(reverse("crm:customer_detail", args=[tricky.pk]))
        self.assertNotContains(response, "<b>1</b>")
        self.assertNotContains(response, "<script>x</script>")
        self.assertContains(response, "&lt;b&gt;1&lt;/b&gt; Road<br>Second line")

    def test_an_unknown_customer_is_the_404_page(self):
        self.login(self.admin)
        self.assertEqual(self.client.get(reverse("crm:customer_detail", args=[9999])).status_code, 404)
        self.assertEqual(self.client.get(reverse("crm:customer_edit", args=[9999])).status_code, 404)


class CreateTests(CustomerScreenCase):
    def post(self, **data):
        base = {"name": "Chidi", "phone": "", "email": "", "address": "", "notes": ""}
        return self.client.post(reverse("crm:customer_new"), {**base, **data}, follow=True)

    def test_a_good_form_saves_the_customer_audits_it_and_opens_its_page(self):
        self.login(self.sales)
        response = self.post(name="Chidi Eze", phone="0802 345 6789", email="chidi@farm.com", address="2 Road")
        customer = Customer.objects.get(name="Chidi Eze")
        self.assertEqual((customer.phone, customer.email, customer.address), ("+2348023456789", "chidi@farm.com", "2 Road"))
        self.assertRedirects(response, reverse("crm:customer_detail", args=[customer.pk]))
        self.assertContains(response, "Customer saved.")
        self.assertTrue(AuditLog.objects.filter(entity_type="CUSTOMER", entity_id=customer.pk, action="CREATE").exists())

    def test_blank_phone_and_email_are_stored_as_none(self):
        self.login(self.sales)
        self.post(name="No Contact")
        customer = Customer.objects.get(name="No Contact")
        self.assertIsNone(customer.phone)
        self.assertIsNone(customer.email)

    def test_the_form_opens_with_a_cancel_link_and_no_request_key(self):
        self.login(self.sales)
        response = self.client.get(reverse("crm:customer_new"))
        self.assertContains(response, 'href="/customers/">Cancel</a>')
        self.assertNotContains(response, "request_key")

    def test_a_missing_name_is_shown_under_the_name_and_saves_nothing(self):
        self.login(self.sales)
        before = Customer.objects.count()
        response = self.post(name="")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This field is required")
        self.assertEqual(Customer.objects.count(), before)

    def test_a_phone_that_cannot_be_right_is_refused_under_the_phone_field(self):
        self.login(self.sales)
        response = self.post(phone="12345")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Customer.objects.filter(name="Chidi").count(), 0)
        self.assertTrue(response.context["form"].errors.get("phone"))

    def test_a_phone_another_customer_has_is_refused_naming_that_customer(self):
        self.login(self.sales)
        response = self.post(phone="08012345678")
        self.assertContains(response, "belongs to Ada Okafor")
        self.assertContains(response, 'role="alert"')
        self.assertEqual(Customer.objects.filter(name="Chidi").count(), 0)

    def test_an_email_another_customer_has_is_refused_ignoring_capitals(self):
        self.login(self.sales)
        response = self.post(email="ADA@FARM.COM")
        self.assertContains(response, "belongs to Ada Okafor")

    def test_what_was_typed_comes_back_after_a_refusal(self):
        self.login(self.sales)
        response = self.post(name="Chidi", phone="08012345678", address="2 Road")
        self.assertContains(response, 'value="Chidi"')
        self.assertContains(response, "2 Road")


class EditTests(CustomerScreenCase):
    def url(self):
        return reverse("crm:customer_edit", args=[self.ada.pk])

    def post(self, **data):
        base = {
            "name": "Ada Okafor",
            "phone": "+2348012345678",
            "email": "ada@farm.com",
            "address": "",
            "notes": "",
        }
        return self.client.post(self.url(), {**base, **data}, follow=True)

    def test_the_form_opens_filled_with_what_is_stored(self):
        self.login(self.sales)
        response = self.client.get(self.url())
        self.assertContains(response, 'value="Ada Okafor"')
        self.assertContains(response, 'value="+2348012345678"')
        self.assertContains(response, 'value="ada@farm.com"')
        self.assertContains(response, f'href="/customers/{self.ada.pk}/">Cancel</a>')

    def test_a_change_is_saved_audited_with_the_difference_and_shown(self):
        self.login(self.sales)
        response = self.post(name="Ada Eze", address="9 New Road")
        self.ada.refresh_from_db()
        self.assertEqual((self.ada.name, self.ada.address), ("Ada Eze", "9 New Road"))
        self.assertRedirects(response, reverse("crm:customer_detail", args=[self.ada.pk]))
        self.assertContains(response, "Customer updated.")
        entry = AuditLog.objects.filter(entity_type="CUSTOMER", entity_id=self.ada.pk, action="UPDATE").get()
        self.assertEqual(entry.changed_values["name"], {"from": "Ada Okafor", "to": "Ada Eze"})
        self.assertNotIn("phone", entry.changed_values)

    def test_a_blank_phone_clears_it(self):
        self.login(self.sales)
        self.post(phone="")
        self.ada.refresh_from_db()
        self.assertIsNone(self.ada.phone)

    def test_sending_it_back_unchanged_is_refused_with_a_message(self):
        self.login(self.sales)
        response = self.post()
        self.assertContains(response, "Nothing was changed.")
        self.assertFalse(AuditLog.objects.filter(entity_type="CUSTOMER", entity_id=self.ada.pk, action="UPDATE").exists())

    def test_a_phone_another_customer_has_is_refused(self):
        Customer.objects.create(name="Bola", phone="+2348099999999")
        self.login(self.sales)
        response = self.post(phone="08099999999")
        self.assertContains(response, "belongs to Bola")
        self.ada.refresh_from_db()
        self.assertEqual(self.ada.phone, "+2348012345678")

    def test_keeping_your_own_phone_and_email_is_not_a_clash(self):
        self.login(self.sales)
        self.post(notes="Pays on Fridays")
        self.ada.refresh_from_db()
        self.assertEqual(self.ada.notes, "Pays on Fridays")
