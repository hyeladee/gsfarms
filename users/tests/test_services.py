import re
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from audit.models import AuditLog
from common.errors import Conflict, NotFound, ValidationFailed
from users import roles, services
from users.shapes import UserData

User = get_user_model()
PASSWORD = "a-long-password-123"


@override_settings(SITE_URL="https://farm.test")
class ServiceTestCase(TestCase):
    def setUp(self):
        call_command("setup_roles", stdout=StringIO())
        self.admin = self.make_user("boss", roles.ADMIN)

    def make_user(self, username, *role_names, password=PASSWORD):
        user = User.objects.create_user(
            username=username, email=f"{username}@example.com", password=password
        )
        user.groups.add(*Group.objects.filter(name__in=role_names))
        return user

    def run_service(self, service, *args):
        """Call a service and run what it queued for after the commit."""
        with self.captureOnCommitCallbacks(execute=True):
            return service(*args)

    def invite(self, username="newbie", email="newbie@example.com"):
        data = UserData(username=username, email=email)
        return self.run_service(services.create_user, data, self.admin)

    def link(self, index=-1):
        return re.search(r"https://farm\.test(\S+)", mail.outbox[index].body)[1]

    def assert_refused(self, error, code, call, *args):
        rows, emails = AuditLog.objects.count(), len(mail.outbox)
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(error) as caught:
                call(*args)
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(AuditLog.objects.count(), rows)
        self.assertEqual(len(mail.outbox), emails)


class PermissionTests(ServiceTestCase):
    def test_every_service_needs_manage_users(self):
        viewer = self.make_user("viewer", roles.VIEWER)
        calls = (
            (services.create_user, UserData("x", "x@example.com"), viewer),
            (services.resend_invite, self.admin.pk, viewer),
            (services.update_user, self.admin.pk, {"first_name": "A"}, viewer),
            (services.assign_user_permissions, viewer.pk, 1, "ADD", viewer),
            (services.deactivate_user, self.admin.pk, viewer),
        )
        with self.assertLogs("users.services", "WARNING"):
            for service, *args in calls:
                with self.subTest(service=service.__name__):
                    self.assert_refused(PermissionDenied, None, service, *args)


class CreateUserTests(ServiceTestCase):
    def test_invites_an_account_with_no_password_or_role(self):
        user = self.invite("  Newbie ")
        self.assertEqual(user.username, "newbie")
        self.assertTrue(user.is_active)
        self.assertFalse(user.has_usable_password())
        self.assertFalse(user.groups.exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["newbie@example.com"])
        self.assertIn("24 hours", mail.outbox[0].body)
        entry = AuditLog.objects.get()
        self.assertEqual(entry.action, "CREATE")
        self.assertEqual(
            set(entry.changed_values),
            {"username", "email", "first_name", "last_name"},
        )

    def test_refuses_bad_or_used_values(self):
        cases = (
            (Conflict, "username_taken", "BOSS", "other@example.com"),
            (Conflict, "email_taken", "other", "Boss@Example.com"),
            (ValidationFailed, "invalid_username", "two words", "a@example.com"),
            (ValidationFailed, "invalid_email", "ok", "not-an-email"),
            (ValidationFailed, "required", "", "a@example.com"),
        )
        for error, code, username, email in cases:
            with self.subTest(code=code):
                self.assert_refused(
                    error,
                    code,
                    services.create_user,
                    UserData(username, email),
                    self.admin,
                )

    def test_no_email_until_the_transaction_commits(self):
        with self.captureOnCommitCallbacks() as callbacks:
            services.create_user(UserData("n", "n@example.com"), self.admin)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(len(callbacks), 1)

    def test_a_failed_send_keeps_the_user(self):
        with mock.patch("users.emails.send_mail", side_effect=OSError):
            with self.assertLogs("users.emails", "ERROR") as logs:
                user = self.invite()
        self.assertTrue(User.objects.filter(pk=user.pk).exists())
        self.assertNotIn("welcome/", logs.output[0])


class WelcomePageTests(ServiceTestCase):
    def open_link(self):
        return self.client.get(self.link(), follow=True)

    def test_user_chooses_a_password_once(self):
        user = self.invite()
        link = self.link()
        page = self.client.get(link, follow=True)
        url = page.redirect_chain[-1][0]
        weak = self.client.post(url, {"new_password1": "123", "new_password2": "123"})
        self.assertEqual(weak.status_code, 200)
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())
        done = self.client.post(
            url,
            {"new_password1": PASSWORD, "new_password2": PASSWORD},
            follow=True,
        )
        self.assertRedirects(done, reverse("users:login"))
        self.assertContains(done, "You can now sign in")
        user.refresh_from_db()
        self.assertTrue(user.check_password(PASSWORD))
        self.assertContains(self.client.get(link, follow=True), "Ask your Admin")

    def test_expired_link(self):
        self.invite()
        with override_settings(PASSWORD_RESET_TIMEOUT=-1):
            self.assertContains(self.open_link(), "Ask your Admin")

    def test_deactivated_user_cannot_sign_in_after_using_the_link(self):
        user = self.invite()
        self.run_service(services.deactivate_user, user.pk, self.admin)
        url = self.open_link().redirect_chain[-1][0]
        self.client.post(url, {"new_password1": PASSWORD, "new_password2": PASSWORD})
        self.assertFalse(self.client.login(username="newbie", password=PASSWORD))


class ResendAndUpdateTests(ServiceTestCase):
    def test_resend_only_while_pending(self):
        user = self.invite()
        self.run_service(services.resend_invite, user.pk, self.admin)
        self.assertEqual(len(mail.outbox), 2)
        self.assert_refused(
            Conflict,
            "invite_accepted",
            services.resend_invite,
            self.admin.pk,
            self.admin,
        )
        self.assert_refused(
            NotFound, "not_found", services.resend_invite, 999999, self.admin
        )

    def test_new_email_kills_the_old_link(self):
        user = self.invite()
        old = self.link()
        changes = {"email": "right@example.com", "username": "Right"}
        self.run_service(services.update_user, user.pk, changes, self.admin)
        self.assertEqual(mail.outbox[-1].to, ["right@example.com"])
        self.assertEqual(len(mail.outbox), 2)
        self.assertContains(self.client.get(old, follow=True), "Ask your Admin")
        entry = AuditLog.objects.first()
        self.assertEqual(
            entry.changed_values["username"], {"from": "newbie", "to": "right"}
        )

    def test_a_name_change_sends_no_email(self):
        user = self.invite()
        self.run_service(
            services.update_user, user.pk, {"first_name": "Ada"}, self.admin
        )
        self.assertEqual(len(mail.outbox), 1)

    def test_login_details_are_fixed_after_accepting(self):
        user = self.make_user("ada")
        for changes in ({"username": "eve"}, {"email": "eve@example.com"}):
            self.assert_refused(
                Conflict,
                "invite_accepted",
                services.update_user,
                user.pk,
                changes,
                self.admin,
            )
        self.run_service(
            services.update_user, user.pk, {"last_name": "Obi"}, self.admin
        )

    def test_refused_changes(self):
        user = self.invite()
        cases = (
            (ValidationFailed, "nothing_to_change", {}),
            (ValidationFailed, "nothing_to_change", {"username": "NEWBIE"}),
            (ValidationFailed, "unknown_field", {"is_superuser": True}),
            (ValidationFailed, "required", {"first_name": None}),
            (Conflict, "email_taken", {"email": "BOSS@example.com"}),
            (Conflict, "username_taken", {"username": "Boss"}),
        )
        for error, code, changes in cases:
            with self.subTest(changes=changes):
                self.assert_refused(
                    error, code, services.update_user, user.pk, changes, self.admin
                )


class RoleTests(ServiceTestCase):
    def role(self, name):
        return Group.objects.get(name=name).pk

    def assign(self, target, name, action):
        return services.assign_user_permissions(
            target.pk, self.role(name), action, self.admin
        )

    def test_add_and_remove(self):
        user = self.make_user("ada")
        self.assign(user, roles.VIEWER, "ADD")
        self.assign(user, roles.FARM_STAFF, "ADD")
        self.assertEqual(user.groups.count(), 2)
        self.assign(user, roles.VIEWER, "REMOVE")
        self.assertEqual(user.groups.get().name, roles.FARM_STAFF)
        self.assertEqual(
            AuditLog.objects.first().changed_values,
            {"role": "Viewer", "action": "REMOVE"},
        )

    def test_refusals(self):
        user = self.make_user("ada", roles.VIEWER)
        pending = self.make_user("new", password=None)
        viewer, admin = self.role(roles.VIEWER), self.role(roles.ADMIN)
        cases = (
            (Conflict, "role_already_held", user.pk, viewer, "ADD"),
            (Conflict, "role_not_held", user.pk, admin, "REMOVE"),
            (Conflict, "invite_pending", pending.pk, viewer, "ADD"),
            (Conflict, "last_admin", self.admin.pk, admin, "REMOVE"),
            (NotFound, "not_found", user.pk, 999999, "ADD"),
            (ValidationFailed, "invalid_choice", user.pk, viewer, "TOGGLE"),
        )
        for error, code, target, group, action in cases:
            with self.subTest(code=code):
                self.assert_refused(
                    error,
                    code,
                    services.assign_user_permissions,
                    target,
                    group,
                    action,
                    self.admin,
                )

    def test_admin_can_go_when_another_remains(self):
        other = self.make_user("second", roles.ADMIN)
        self.assign(other, roles.ADMIN, "REMOVE")
        self.assertFalse(other.groups.exists())


class DeactivateTests(ServiceTestCase):
    def test_signs_the_user_out(self):
        user = self.make_user("ada")
        self.client.force_login(user)
        services.deactivate_user(user.pk, self.admin)
        response = self.client.get(reverse("users:password_change"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            AuditLog.objects.get(action="UPDATE").changed_values,
            {"is_active": {"from": True, "to": False}},
        )
        self.assert_refused(
            Conflict, "user_inactive", services.deactivate_user, user.pk, self.admin
        )

    def test_not_yourself_and_not_the_last_admin(self):
        self.assert_refused(
            Conflict,
            "cannot_deactivate_self",
            services.deactivate_user,
            self.admin.pk,
            self.admin,
        )
        # A superuser may manage users without holding the Admin role.
        root = User.objects.create_superuser("root", "root@example.com", PASSWORD)
        self.assert_refused(
            Conflict, "last_admin", services.deactivate_user, self.admin.pk, root
        )
