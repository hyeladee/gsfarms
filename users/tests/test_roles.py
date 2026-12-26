from io import StringIO
from unittest import mock

from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.core.exceptions import PermissionDenied
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from audit.models import AuditLog
from users import roles
from users.services import authorize, may_view

User = get_user_model()
PASSWORD = "a-long-password-123"


def make_user(username, **extra):
    return User.objects.create_user(
        username=username,
        email=f"{username.lower()}@example.com",
        password=PASSWORD,
        **extra,
    )


def setup_roles():
    call_command("setup_roles", stdout=StringIO())


def held(role):
    return {
        f"{p.content_type.app_label}.{p.codename}"
        for p in Group.objects.get(name=role).permissions.all()
    }


class UsernameTests(TestCase):
    def test_saved_in_lower_case(self):
        self.assertEqual(make_user("Dave").username, "dave")

    def test_sign_in_ignores_case(self):
        user = make_user("dave")
        self.assertEqual(authenticate(username="DaVe", password=PASSWORD), user)

    def test_login_page_ignores_case(self):
        make_user("dave")
        response = self.client.post(
            reverse("users:login"), {"username": "Dave", "password": PASSWORD}
        )
        self.assertRedirects(response, reverse("web:home"))

    def test_database_refuses_the_same_name_in_other_case(self):
        make_user("dave")
        # create() skips the lower-casing, so only the constraint can stop it.
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create(username="DAVE", email="other@example.com")


class SetupRolesTests(TestCase):
    def test_creates_every_role_with_exactly_its_permissions(self):
        setup_roles()
        self.assertEqual(Group.objects.count(), 7)
        for role, names in roles.ROLE_PERMISSIONS.items():
            with self.subTest(role=role):
                self.assertEqual(held(role), set(names))

    def test_running_again_repairs_roles_and_keeps_members(self):
        setup_roles()
        user = make_user("dave")
        admin = Group.objects.get(name=roles.ADMIN)
        user.groups.add(admin)
        admin.permissions.set(
            [Permission.objects.get(codename="delete_auditlog")]
        )
        setup_roles()
        self.assertEqual(held(roles.ADMIN), set(roles.ROLE_PERMISSIONS[roles.ADMIN]))
        self.assertEqual(list(user.groups.all()), [admin])

    def test_unknown_permission_changes_nothing(self):
        bad = {"First": frozenset(), "Second": frozenset({"users.no_such"})}
        with mock.patch.dict(roles.ROLE_PERMISSIONS, bad, clear=True):
            with self.assertRaises(CommandError):
                setup_roles()
        self.assertFalse(Group.objects.exists())


class AuthorizeTests(TestCase):
    def setUp(self):
        setup_roles()
        self.user = make_user("dave")

    def give(self, *names):
        self.user.groups.add(*Group.objects.filter(name__in=names))
        # A fresh object, because Django caches permissions on the instance.
        self.user = User.objects.get(pk=self.user.pk)

    def assert_denied(self, user, perm="users.manage_users"):
        with self.assertLogs("users.services", "WARNING") as logs:
            with self.assertRaises(PermissionDenied):
                authorize(user, perm)
        self.assertIn(f"permission={perm}", logs.output[0])
        self.assertIn("service=assert_denied", logs.output[0])

    def test_denied_without_a_role_and_nothing_is_written(self):
        self.assert_denied(self.user)
        self.assertFalse(AuditLog.objects.exists())

    def test_allowed_with_the_role(self):
        self.give(roles.ADMIN)
        self.assertIsNone(authorize(self.user, "users.manage_users"))

    def test_obj_is_ignored(self):
        self.give(roles.ADMIN)
        self.assertIsNone(authorize(self.user, "users.manage_users", obj=self.user))

    def test_roles_combine_and_give_nothing_extra(self):
        self.give(roles.VIEWER, roles.FARM_STAFF)
        authorize(self.user, "audit.view_auditlog")
        self.assert_denied(self.user)

    def test_inactive_and_anonymous_users_are_denied(self):
        self.give(roles.ADMIN)
        self.user.is_active = False
        self.assert_denied(self.user)
        self.assert_denied(AnonymousUser())

    def test_may_view(self):
        self.assertFalse(may_view(self.user, AuditLog))
        self.give(roles.VIEWER)
        self.assertTrue(may_view(self.user, AuditLog))
        self.assertFalse(may_view(AnonymousUser(), AuditLog))
