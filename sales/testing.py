"""Helpers shared by the sales tests. Not used by any running code."""

from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase

from crm.services import create_customer
from crm.shapes import CustomerData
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


class SalesTestCase(TestCase):
    def setUp(self):
        call_command("setup_roles", stdout=StringIO())
        self.admin = make_user("admin", roles.ADMIN)
        self.manager = make_user("salesmanager", roles.SALES_MANAGER)
        self.staff = make_user("salesstaff", roles.SALES_STAFF)
        self.accountant = make_user("accountant", roles.ACCOUNTANT)
        self.viewer = make_user("viewer", roles.VIEWER)
        self.farm_staff = make_user("farmstaff", roles.FARM_STAFF)
        self.customer = create_customer(CustomerData(name="Ada"), self.admin)
        self.other_customer = create_customer(CustomerData(name="Musa"), self.admin)
