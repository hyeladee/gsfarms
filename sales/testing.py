"""Helpers shared by the sales tests. Not used by any running code."""

from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase

from datetime import timedelta
from decimal import Decimal

from common.dates import today
from crm.services import create_customer
from crm.shapes import CustomerData
from farm import services as farm_services
from sales import services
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
        self.product = farm_services.create_product("Broiler", self.admin, sku="BR-01")
        self.batch = self.new_batch("B-001", 1000)

    def new_batch(self, code, qty, product=None, **kwargs):
        return farm_services.create_batch(
            (product or self.product).pk,
            code,
            qty,
            today() - timedelta(days=3),
            self.admin,
            **kwargs,
        )

    def add_item(self, sale, qty=10, price="100.00", batch=None, user=None):
        batch = batch or self.batch
        return services.add_sale_item(
            sale.pk, batch.product_id, batch.pk, qty, Decimal(price), user or self.staff
        )
