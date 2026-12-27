"""
Step 26a: the layout, the menu, the error pages and "every page needs a sign-in".
"""

from io import StringIO

from django.contrib.auth.models import Group
from django.contrib.staticfiles import finders
from django.core.management import call_command
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from django.urls import URLPattern, URLResolver, get_resolver
from django.views.defaults import bad_request, page_not_found, permission_denied, server_error

from users.models import User
from web.navigation import NAV, NavItem, menu_for

# The only pages a person may open without signing in. A new public page has to
# be added here on purpose.
PUBLIC = {
    "users:login",
    "users:welcome",
    "users:password_reset",
    "users:password_reset_done",
    "users:password_reset_confirm",
    "users:password_reset_complete",
}


def make(name, role):
    user = User.objects.create(username=name, email=f"{name}@example.com")
    user.groups.add(Group.objects.get(name=role))
    return user


def all_routes(patterns=None, prefix="", namespace=""):
    """(namespaced name, view) for every route of the project's own apps."""
    patterns = get_resolver().url_patterns if patterns is None else patterns
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            inner = pattern.namespace
            if pattern.app_name == "admin":
                continue
            yield from all_routes(
                pattern.url_patterns, prefix, f"{namespace}{inner}:" if inner else namespace
            )
        elif isinstance(pattern, URLPattern) and pattern.name:
            yield f"{namespace}{pattern.name}", pattern.callback


class SignInRequiredTests(TestCase):
    def test_exactly_the_public_pages_are_open_to_anyone(self):
        open_pages = {
            name for name, view in all_routes() if getattr(view, "login_required", True) is False
        }
        self.assertEqual(open_pages, PUBLIC)

    def test_the_home_page_sends_a_visitor_to_the_sign_in_page(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/users/login", response["Location"])

    def test_the_sign_in_and_reset_pages_open_for_a_visitor(self):
        for url in ("/users/login", "/users/password-reset", "/users/welcome/bad/link"):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_the_admin_keeps_its_own_sign_in(self):
        self.assertEqual(self.client.get("/admin/login/").status_code, 200)

    def test_signing_out_needs_a_session(self):
        response = self.client.post("/users/logout")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/users/login", response["Location"])


class LayoutTests(TestCase):
    def setUp(self):
        call_command("setup_roles", stdout=StringIO())

    def test_the_home_page_greets_the_user_and_has_a_sign_out_button(self):
        self.client.force_login(make("ada", "Viewer"))
        response = self.client.get("/")
        self.assertContains(response, "Welcome, ada")
        self.assertContains(response, 'action="/users/logout"')
        self.assertContains(response, "viewport")

    def test_the_stylesheet_is_built_and_not_empty(self):
        path = finders.find("css/tailwind-styles.css")
        self.assertIsNotNone(path)
        css = open(path, encoding="utf-8").read()
        self.assertGreater(len(css), 3000, "run `npm run tw:minify` and commit the result")
        for needed in (".btn", ".card", "bg-green-900", "border-red-300"):
            self.assertIn(needed, css)


class MenuTests(TestCase):
    ITEMS = [
        NavItem("Password", "users:password_change", "users.view_user"),
        NavItem("Needs a perm nobody has", "users:password_change", "users.no_such_thing"),
        NavItem("Page not built yet", "nosuch:page", "users.view_user"),
    ]

    def setUp(self):
        call_command("setup_roles", stdout=StringIO())

    def test_an_item_shows_only_with_its_permission_and_an_existing_page(self):
        menu = menu_for(make("ada", "Viewer"), self.ITEMS)
        self.assertEqual([item["label"] for item in menu], ["Password"])
        self.assertEqual(menu[0]["url"], "/users/password-change")

    def test_a_user_without_the_permission_sees_nothing(self):
        self.assertEqual(menu_for(make("bob", "Farm Staff"), self.ITEMS), [])

    def test_every_planned_item_names_a_real_permission(self):
        from django.contrib.auth.models import Permission

        known = {
            f"{p.content_type.app_label}.{p.codename}" for p in Permission.objects.select_related("content_type")
        }
        for item in NAV:
            self.assertIn(item.permission, known, item.label)

    def test_the_menu_appears_in_the_page_header(self):
        from unittest import mock

        user = make("ada", "Viewer")
        self.client.force_login(user)
        with mock.patch("web.context_processors.menu_for", return_value=[{"label": "Customers", "url": "/c/"}]):
            response = self.client.get("/")
        self.assertContains(response, 'href="/c/"')
        self.assertContains(response, "Customers")


class ErrorPageTests(TestCase):
    def setUp(self):
        call_command("setup_roles", stdout=StringIO())

    def test_each_error_page_explains_itself_in_plain_words(self):
        request = RequestFactory().get("/x")
        request.user = make("ada", "Viewer")
        cases = (
            (permission_denied(request, Exception()), 403, "not allowed"),
            (page_not_found(request, Exception()), 404, "not found"),
            (bad_request(request, Exception()), 400, "could not understand"),
        )
        for response, status, words in cases:
            with self.subTest(status=status):
                self.assertEqual(response.status_code, status)
                self.assertIn(words, response.content.decode())

    def test_the_server_error_page_stands_alone(self):
        response = server_error(RequestFactory().get("/x"))
        self.assertEqual(response.status_code, 500)
        html = response.content.decode()
        self.assertIn("Something went wrong", html)
        self.assertNotIn("<nav", html)

    def test_an_unknown_address_shows_the_404_page_with_the_layout(self):
        self.client.force_login(User.objects.create(username="ada", email="a@example.com"))
        response = self.client.get("/no/such/page")
        self.assertContains(response, "not found", status_code=404)
        self.assertContains(response, "GS Farms", status_code=404)
