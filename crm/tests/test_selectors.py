from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from common.errors import NotFound

from crm import selectors
from crm.models import Customer


class CustomerSelectorTests(TestCase):
    def test_customer_exists(self):
        customer = Customer.objects.create(name="Ada")
        self.assertTrue(selectors.customer_exists(customer.pk))
        self.assertFalse(selectors.customer_exists(customer.pk + 1))


class CustomerListTests(TestCase):
    def make(self, *names, **extra):
        return [Customer.objects.create(name=name, **extra) for name in names]

    def names(self, **kwargs):
        return [row.name for row in selectors.customer_list(**kwargs).items]

    def test_the_list_is_by_name_ignoring_capitals_then_id(self):
        self.make("bola", "Ada", "Chidi", "ada")
        self.assertEqual(self.names(), ["Ada", "ada", "bola", "Chidi"])
        first, second = [r.id for r in selectors.customer_list().items][:2]
        self.assertLess(first, second)

    def test_search_finds_part_of_a_name_phone_or_email_ignoring_capitals(self):
        Customer.objects.create(name="Ada Okafor", phone="+2348012345678", email="ada@farm.com")
        Customer.objects.create(name="Bola", phone="+2348099999999", email="bola@shop.com")
        self.assertEqual(self.names(search="okaf"), ["Ada Okafor"])
        self.assertEqual(self.names(search="SHOP.COM"), ["Bola"])
        self.assertEqual(self.names(search="99999"), ["Bola"])
        self.assertEqual(self.names(search="  ada  "), ["Ada Okafor"])
        self.assertEqual(self.names(search="nobody"), [])

    def test_a_phone_typed_the_local_way_finds_the_stored_international_one(self):
        Customer.objects.create(name="Ada", phone="+2348012345678")
        Customer.objects.create(name="Bola", phone="+2348099999999")
        for typed in ("08012345678", "0801 234 5678", "0801-234-5678"):
            with self.subTest(typed=typed):
                self.assertEqual(self.names(search=typed), ["Ada"])

    def test_paging_gives_the_total_and_corrects_a_page_number_that_does_not_exist(self):
        self.make(*[f"C{n:03d}" for n in range(55)])
        first = selectors.customer_list()
        self.assertEqual((len(first.items), first.total, first.page, first.pages), (50, 55, 1, 2))
        second = selectors.customer_list(page=2)
        self.assertEqual([r.name for r in second.items], [f"C{n:03d}" for n in range(50, 55)])
        self.assertTrue(second.has_previous and not second.has_next)
        self.assertEqual(selectors.customer_list(page=99).page, 2)
        self.assertEqual(selectors.customer_list(page=0).page, 1)
        self.assertEqual(selectors.customer_list(page=-5).page, 1)

    def test_a_page_size_is_kept_between_1_and_200(self):
        self.make(*[f"C{n:03d}" for n in range(210)])
        self.assertEqual(len(selectors.customer_list(page_size=500).items), 200)
        self.assertEqual(len(selectors.customer_list(page_size=0).items), 1)
        self.assertEqual(len(selectors.customer_list(page_size=10).items), 10)

    def test_an_empty_list_is_one_empty_page(self):
        page = selectors.customer_list()
        self.assertEqual((page.items, page.total, page.page, page.pages), ((), 0, 1, 1))

    def test_the_number_of_queries_does_not_depend_on_the_number_of_customers(self):
        self.make("A")
        with CaptureQueriesContext(connection) as one:
            selectors.customer_list()
        self.make(*[f"B{n}" for n in range(30)])
        with CaptureQueriesContext(connection) as many:
            selectors.customer_list()
        self.assertEqual(len(one), len(many))


class GetCustomerTests(TestCase):
    def test_it_returns_what_is_stored(self):
        customer = Customer.objects.create(
            name="Ada", phone="+2348012345678", email="a@b.com", address="1 Road", notes="n"
        )
        info = selectors.get_customer(customer.pk)
        self.assertEqual(
            (info.id, info.name, info.phone, info.email, info.address, info.notes),
            (customer.pk, "Ada", "+2348012345678", "a@b.com", "1 Road", "n"),
        )

    def test_none_stays_none(self):
        customer = Customer.objects.create(name="Ada")
        info = selectors.get_customer(customer.pk)
        self.assertIsNone(info.phone)
        self.assertIsNone(info.email)

    def test_an_unknown_customer_is_not_found(self):
        with self.assertRaises(NotFound):
            selectors.get_customer(999)
