from django.test import TestCase

from crm import selectors
from crm.models import Customer


class CustomerSelectorTests(TestCase):
    def test_customer_exists(self):
        customer = Customer.objects.create(name="Ada")
        self.assertTrue(selectors.customer_exists(customer.pk))
        self.assertFalse(selectors.customer_exists(customer.pk + 1))
