"""Django admin shows users and roles and never changes them (doc §2.4.5)."""

from django.contrib import admin
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from common.admin import ReadOnlyAdmin
from users.models import Role, User


class AdminIsReadOnlyTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser("boss", "boss@example.com", "a-long-pass-123")
        self.client.force_login(self.boss)
        self.group = Group.objects.create(name="Some role")

    def test_users_and_roles_use_the_read_only_admin(self):
        for model in (User, Role):
            with self.subTest(model=model):
                self.assertIsInstance(admin.site._registry[model], ReadOnlyAdmin)

    def test_roles_are_listed_under_users_and_not_under_authentication(self):
        self.assertFalse(admin.site.is_registered(Group))
        apps = {app["app_label"]: [m["object_name"] for m in app["models"]]
                for app in admin.site.get_app_list(type("R", (), {"user": self.boss, "path": "/admin/"})())}
        self.assertIn("Role", apps["users"])
        self.assertNotIn("auth", apps)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 200)

    def test_a_role_made_through_the_proxy_is_the_same_row_as_the_group(self):
        self.assertEqual(Role.objects.get(pk=self.group.pk).name, "Some role")
        self.assertEqual(Role.objects.count(), Group.objects.count())

    def test_even_a_superuser_cannot_add_change_or_delete_a_role(self):
        model_admin = admin.site._registry[Role]
        request = type("R", (), {"user": self.boss})()
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request, self.group))
        self.assertFalse(model_admin.has_delete_permission(request, self.group))

    def test_the_role_list_and_page_open_but_the_forms_do_not(self):
        self.assertEqual(self.client.get(reverse("admin:users_role_changelist")).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:users_role_change", args=[self.group.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:users_role_add")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:users_role_delete", args=[self.group.pk])).status_code, 403)

    def test_a_post_cannot_rename_a_role(self):
        self.client.post(reverse("admin:users_role_change", args=[self.group.pk]), {"name": "Renamed", "permissions": []})
        self.group.refresh_from_db()
        self.assertEqual(self.group.name, "Some role")
        self.client.post(reverse("admin:users_role_add"), {"name": "Another", "permissions": []})
        self.assertFalse(Group.objects.filter(name="Another").exists())
