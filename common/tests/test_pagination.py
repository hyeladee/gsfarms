from django.contrib.auth.models import Group
from django.test import TestCase

from common.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, Page, clean_page_size, make_page


class PageShapeTests(TestCase):
    def test_the_figures_of_a_page(self):
        page = Page(items=(1, 2), total=101, page=2, page_size=50)
        self.assertEqual(page.pages, 3)
        self.assertTrue(page.has_previous and page.has_next)
        self.assertEqual((page.previous_page, page.next_page), (1, 3))

    def test_an_empty_list_has_one_page(self):
        page = Page(items=(), total=0, page=1, page_size=50)
        self.assertEqual(page.pages, 1)
        self.assertFalse(page.has_previous or page.has_next)

    def test_a_full_last_page_does_not_make_an_extra_page(self):
        self.assertEqual(Page(items=(), total=100, page=2, page_size=50).pages, 2)
        self.assertEqual(Page(items=(), total=101, page=2, page_size=50).pages, 3)

    def test_the_limits_are_those_of_the_doc(self):
        self.assertEqual((DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE), (50, 200))
        self.assertEqual([clean_page_size(n) for n in (-3, 0, 1, 200, 201)], [1, 1, 1, 200, 200])


class MakePageTests(TestCase):
    def setUp(self):
        for n in range(7):
            Group.objects.create(name=f"G{n}")
        self.groups = Group.objects.order_by("name")

    def names(self, page):
        return [item for item in page.items]

    def test_it_cuts_the_page_and_counts_the_whole_list(self):
        page = make_page(self.groups, 2, 3, lambda g: g.name)
        self.assertEqual(self.names(page), ["G3", "G4", "G5"])
        self.assertEqual((page.total, page.page, page.pages), (7, 2, 3))

    def test_the_last_page_may_be_short(self):
        self.assertEqual(self.names(make_page(self.groups, 3, 3, lambda g: g.name)), ["G6"])

    def test_a_page_number_outside_the_list_is_corrected(self):
        self.assertEqual(make_page(self.groups, 50, 3, lambda g: g.name).page, 3)
        self.assertEqual(make_page(self.groups, 0, 3, lambda g: g.name).page, 1)
