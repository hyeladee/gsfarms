"""
Step 26a: the shared screen pieces (common/forms.py and common/views.py).

A small set of test-only routes stands in for a real screen, so the behaviour
every later screen relies on is tested once: the 403 page, the retry that keeps
its `request_key`, a refusal shown under its field or as a banner, 404, and the
POST-only action buttons.
"""

import datetime
import uuid
from decimal import Decimal
from io import StringIO

from django import forms
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import include, path

from common.errors import Conflict, NotFound, ValidationFailed
from common.forms import DateField, MoneyField, ReasonField, RequestKeyForm
from django.views.generic import TemplateView

from common.views import ScreenMixin, ServiceActionView, ServiceFormView
from config.urls import urlpatterns as project_urls
from users.models import User


class PayForm(RequestKeyForm):
    amount = MoneyField()
    when = DateField()


class ReasonForm(forms.Form):
    reason = ReasonField()


CALLS = []
BEHAVIOUR = {"raise": None}


def _behave():
    if BEHAVIOUR["raise"] is not None:
        raise BEHAVIOUR["raise"]


class PayView(ServiceFormView):
    permission_required = "crm.view_customer"
    form_class = PayForm
    title = "Take payment"
    submit_label = "Pay"
    success_message = "Payment saved."

    def call_service(self, form):
        CALLS.append(dict(form.cleaned_data, user=self.request.user))
        _behave()
        return object()

    def get_success_url(self):
        return "/t/done/"


class MissingView(ScreenMixin, TemplateView):
    permission_required = "crm.view_customer"
    template_name = "index.html"

    def get_context_data(self, **kwargs):
        _behave()
        return super().get_context_data(**kwargs)


class PayWithCancelView(PayView):
    def get_cancel_url(self):
        return "/t/done/"


class VoidView(ServiceActionView):
    permission_required = "crm.view_customer"
    form_class = ReasonForm
    success_message = "Voided."

    def call_service(self, form):
        CALLS.append(form.cleaned_data)
        _behave()

    def get_success_url(self):
        return "/t/done/"


class ConfirmView(ServiceActionView):
    permission_required = "crm.view_customer"
    success_message = "Confirmed."

    def call_service(self, form):
        _behave()

    def get_success_url(self):
        return "/t/done/"


def done(request):
    # A real page that extends the base layout, so messages are shown on it.
    from django.shortcuts import render

    return render(request, "index.html")


urlpatterns = project_urls + [
    path("t/pay/", PayView.as_view()),
    path("t/void/", VoidView.as_view()),
    path("t/confirm/", ConfirmView.as_view()),
    path("t/missing/", MissingView.as_view()),
    path("t/pay-cancel/", PayWithCancelView.as_view()),
    path("t/done/", done),
]


@override_settings(ROOT_URLCONF=__name__)
class ScreenTestCase(TestCase):
    def setUp(self):
        CALLS.clear()
        BEHAVIOUR["raise"] = None
        call_command("setup_roles", stdout=StringIO())
        self.allowed = self.user("allowed", "Viewer")
        self.denied = self.user("denied", "Farm Staff")

    def user(self, name, role):
        user = User.objects.create(username=name, email=f"{name}@example.com")
        user.groups.add(Group.objects.get(name=role))
        return user

    def key_in(self, response):
        html = response.content.decode()
        marker = 'name="request_key" value="'
        start = html.index(marker) + len(marker)
        return html[start : start + 36]


class FormPageTests(ScreenTestCase):
    def test_the_page_needs_a_signed_in_user(self):
        response = self.client.get("/t/pay/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/users/login", response["Location"])

    def test_a_user_without_the_permission_sees_the_403_page(self):
        self.client.force_login(self.denied)
        response = self.client.get("/t/pay/")
        self.assertContains(response, "not allowed", status_code=403)
        response = self.client.post("/t/pay/", {"amount": "10.00", "request_key": uuid.uuid4()})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(CALLS, [])

    def test_the_form_opens_with_a_fresh_request_key_each_time(self):
        self.client.force_login(self.allowed)
        first = self.client.get("/t/pay/")
        second = self.client.get("/t/pay/")
        self.assertContains(first, "Take payment")
        uuid.UUID(self.key_in(first))
        self.assertNotEqual(self.key_in(first), self.key_in(second))

    def test_a_good_post_calls_the_service_once_and_shows_a_message(self):
        self.client.force_login(self.allowed)
        key = uuid.uuid4()
        response = self.client.post(
            "/t/pay/", {"amount": "12.50", "when": "2026-12-01", "request_key": key}, follow=True
        )
        self.assertEqual(len(CALLS), 1)
        call = CALLS[0]
        self.assertEqual(call["amount"], Decimal("12.50"))
        self.assertEqual(call["when"], datetime.date(2026, 12, 1))
        self.assertEqual(call["request_key"], key)
        self.assertEqual(call["user"], self.allowed)
        self.assertContains(response, "Payment saved.")
        self.assertContains(response, "border-green-300")

    def test_a_blank_date_means_today_so_the_service_gets_none(self):
        self.client.force_login(self.allowed)
        self.client.post("/t/pay/", {"amount": "1.00", "when": "", "request_key": uuid.uuid4()})
        self.assertIsNone(CALLS[0]["when"])

    def test_a_refusal_naming_a_field_shows_under_that_field_and_keeps_the_key(self):
        self.client.force_login(self.allowed)
        BEHAVIOUR["raise"] = ValidationFailed("too_much", "That is too much.", "amount")
        key = uuid.uuid4()
        response = self.client.post("/t/pay/", {"amount": "5.00", "request_key": key})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "That is too much.")
        self.assertNotContains(response, 'role="alert"')
        self.assertEqual(self.key_in(response), str(key))

    def test_a_refusal_naming_no_form_field_shows_as_a_banner(self):
        self.client.force_login(self.allowed)
        BEHAVIOUR["raise"] = ValidationFailed("odd", "Odd thing.", "not_a_field")
        response = self.client.post("/t/pay/", {"amount": "5.00", "request_key": uuid.uuid4()})
        self.assertContains(response, 'role="alert"')
        self.assertContains(response, "Odd thing.")

    def test_a_conflict_shows_as_a_banner_and_keeps_the_key(self):
        self.client.force_login(self.allowed)
        BEHAVIOUR["raise"] = Conflict("overdraft", "The account does not hold that much.")
        key = uuid.uuid4()
        response = self.client.post("/t/pay/", {"amount": "5.00", "request_key": key})
        self.assertContains(response, 'role="alert"')
        self.assertContains(response, "does not hold that much")
        self.assertEqual(self.key_in(response), str(key))

    def test_a_missing_record_shows_the_404_page(self):
        self.client.force_login(self.allowed)
        BEHAVIOUR["raise"] = NotFound("Sale", 9)
        response = self.client.post("/t/pay/", {"amount": "5.00", "request_key": uuid.uuid4()})
        self.assertContains(response, "not found", status_code=404)

    def test_a_permission_refusal_from_the_service_shows_the_403_page(self):
        self.client.force_login(self.allowed)
        BEHAVIOUR["raise"] = PermissionDenied()
        response = self.client.post("/t/pay/", {"amount": "5.00", "request_key": uuid.uuid4()})
        self.assertEqual(response.status_code, 403)

    def test_a_bad_request_key_or_amount_never_reaches_the_service(self):
        self.client.force_login(self.allowed)
        for data in (
            {"amount": "5.00", "request_key": "not-a-uuid"},
            {"amount": "5.00"},
            {"amount": "0", "request_key": uuid.uuid4()},
            {"amount": "-3", "request_key": uuid.uuid4()},
            {"amount": "1.234", "request_key": uuid.uuid4()},
            {"amount": "abc", "request_key": uuid.uuid4()},
        ):
            with self.subTest(data=data):
                response = self.client.post("/t/pay/", data)
                self.assertEqual(response.status_code, 200)
        self.assertEqual(CALLS, [])


class ActionButtonTests(ScreenTestCase):
    def test_only_post_is_allowed(self):
        self.client.force_login(self.allowed)
        self.assertEqual(self.client.get("/t/confirm/").status_code, 405)

    def test_it_needs_sign_in_and_the_permission(self):
        self.assertEqual(self.client.post("/t/confirm/").status_code, 302)
        self.client.force_login(self.denied)
        self.assertEqual(self.client.post("/t/confirm/").status_code, 403)

    def test_success_comes_back_as_a_message(self):
        self.client.force_login(self.allowed)
        response = self.client.post("/t/void/", {"reason": "typed twice"}, follow=True)
        self.assertContains(response, "Voided.")
        self.assertEqual(CALLS, [{"reason": "typed twice"}])

    def test_a_refusal_comes_back_as_a_red_message_and_changes_nothing(self):
        self.client.force_login(self.allowed)
        BEHAVIOUR["raise"] = Conflict("already_voided", "This record is already voided.")
        response = self.client.post("/t/void/", {"reason": "typed twice"}, follow=True)
        self.assertContains(response, "already voided")
        self.assertContains(response, "border-red-300")

    def test_a_missing_reason_never_reaches_the_service(self):
        self.client.force_login(self.allowed)
        response = self.client.post("/t/void/", {"reason": ""}, follow=True)
        self.assertEqual(CALLS, [])
        self.assertContains(response, "required")

    def test_a_missing_record_shows_the_404_page(self):
        self.client.force_login(self.allowed)
        BEHAVIOUR["raise"] = NotFound("Sale", 3)
        self.assertEqual(self.client.post("/t/confirm/").status_code, 404)


class NotFoundAnywhereTests(ScreenTestCase):
    def test_a_missing_record_found_while_the_page_opens_is_a_404_not_a_server_error(self):
        self.client.force_login(self.allowed)
        BEHAVIOUR["raise"] = NotFound("Sale", 9)
        response = self.client.get("/t/missing/")
        self.assertContains(response, "not found", status_code=404)

    def test_the_cancel_link_is_shown_only_when_the_screen_gives_one(self):
        self.client.force_login(self.allowed)
        self.assertNotContains(self.client.get("/t/pay/"), "Cancel")
        self.assertContains(self.client.get("/t/pay-cancel/"), 'href="/t/done/">Cancel</a>')


class FieldTests(SimpleTestCase):
    def test_money_accepts_two_places_and_refuses_the_rest(self):
        field = MoneyField()
        self.assertEqual(field.clean("1450.50"), Decimal("1450.50"))
        self.assertEqual(field.clean("0.01"), Decimal("0.01"))
        for bad in ("0", "0.00", "-1", "1.001", "x", "", "123456789012345.00"):
            with self.subTest(bad=bad), self.assertRaises(forms.ValidationError):
                field.clean(bad)

    def test_a_date_is_optional_and_iso(self):
        field = DateField()
        self.assertIsNone(field.clean(""))
        self.assertEqual(field.clean("2026-12-26"), datetime.date(2026, 12, 26))
        with self.assertRaises(forms.ValidationError):
            field.clean("26/12/2026")

    def test_two_new_forms_never_share_a_key(self):
        self.assertNotEqual(PayForm()["request_key"].value(), PayForm()["request_key"].value())
