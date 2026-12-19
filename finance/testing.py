"""Helpers shared by the finance tests. Not used by any running code."""

from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase

from common.dates import today
from users import roles

User = get_user_model()


def make_user(username, *role_names):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="a-long-password-123",
    )
    user.groups.add(*Group.objects.filter(name__in=role_names))
    return user


class FinanceTestCase(TestCase):
    def setUp(self):
        call_command("setup_roles", stdout=StringIO())
        self.admin = make_user("admin", roles.ADMIN)
        self.accountant = make_user("accountant", roles.ACCOUNTANT)
        self.today = today()
