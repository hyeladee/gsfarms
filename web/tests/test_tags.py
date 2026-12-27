from decimal import Decimal

from django.test import SimpleTestCase

from web.templatetags.screen_tags import naira


class NairaTests(SimpleTestCase):
    def test_money_has_the_sign_commas_and_two_places(self):
        self.assertEqual(naira(Decimal("1234.5")), "₦1,234.50")
        self.assertEqual(naira(Decimal("0")), "₦0.00")
        self.assertEqual(naira(Decimal("120000")), "₦120,000.00")
        self.assertEqual(naira(Decimal("1234567.891")), "₦1,234,567.89")

    def test_a_negative_amount_keeps_its_minus_in_front(self):
        self.assertEqual(naira(Decimal("-50.5")), "-₦50.50")

    def test_text_that_is_not_a_number_is_shown_as_it_is(self):
        self.assertEqual(naira("abc"), "abc")
        self.assertEqual(naira(None), "None")
