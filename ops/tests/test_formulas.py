"""
Step 25: every derived figure has a hand-worked test (architecture doc §2.1,
principle 3: derived figures are defined in one named place and pinned by tests
with fixed numbers).

FIGURES lists every public function of a selectors.py that works out a figure,
with the test that pins it. NOT_FIGURES lists the lookups and checks that are
not formulas. A new selector that is on neither list fails the first test, so
nobody adds a figure without a test. The second test checks that each pinned
test exists and really asserts something.
"""

import importlib
import inspect
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
APPS = ("farm", "sales", "finance", "crm")

FIGURES = (
    ("farm.live_quantity", "farm.tests.test_figures.BatchFigureTests.test_bulk_equals_the_single_record_functions"),
    ("farm.quarantined_quantity", "farm.tests.test_figures.QuarantineTotalsTests.test_the_totals_agree_with_the_current_figure"),
    ("farm.quarantine_remaining", "farm.tests.test_figures.QuarantineRemainingTests.test_bulk_equals_the_single_record_function"),
    ("farm.available_quantity", "farm.tests.test_figures.BatchFigureTests.test_bulk_equals_the_single_record_functions"),
    ("farm.quarantine_totals", "farm.tests.test_figures.QuarantineTotalsTests.test_fixed_figures"),
    ("farm.birds_placed", "farm.tests.test_figures.BatchFigureTests.test_birds_placed_counts_placements_less_those_voided"),
    ("farm.mortality_rate", "farm.tests.test_figures.BatchFigureTests.test_bulk_equals_the_single_record_functions"),
    ("farm.batch_figures", "farm.tests.test_figures.BatchFigureTests.test_fixed_figures_for_each_batch"),
    ("farm.quarantine_totals_many", "farm.tests.test_figures.QuarantineTotalsTests.test_bulk_equals_the_single_record_function"),
    ("farm.quarantine_remaining_many", "farm.tests.test_figures.QuarantineRemainingTests.test_bulk_equals_the_single_record_function"),
    ("sales.subtotal", "sales.tests.test_figures.SaleFigureTests.test_bulk_equals_the_single_record_functions"),
    ("sales.quantity_on_sale", "sales.tests.test_items.SubtotalTests.test_quantity_on_sale_counts_one_batch"),
    ("sales.total", "sales.tests.test_figures.SaleFigureTests.test_bulk_equals_the_single_record_functions"),
    ("sales.batch_ids", "sales.tests.test_confirm.SelectorTests.test_total_and_batch_ids"),
    ("sales.returned_quantity", "sales.tests.test_figures.ReturnQuantityTests.test_bulk_equals_the_single_record_functions"),
    ("sales.returnable_quantity", "sales.tests.test_figures.ReturnQuantityTests.test_bulk_equals_the_single_record_functions"),
    ("sales.return_status", "sales.tests.test_figures.SaleFigureTests.test_bulk_equals_the_single_record_functions"),
    ("sales.amount_paid", "sales.tests.test_figures.SaleFigureTests.test_bulk_equals_the_single_record_functions"),
    ("sales.amount_refunded", "sales.tests.test_figures.SaleFigureTests.test_bulk_equals_the_single_record_functions"),
    ("sales.amount_adjusted", "sales.tests.test_figures.SaleFigureTests.test_bulk_equals_the_single_record_functions"),
    ("sales.net_paid", "sales.tests.test_figures.NewSingleFunctionTests.test_the_worked_example_of_the_doc"),
    ("sales.effective_total", "sales.tests.test_figures.NewSingleFunctionTests.test_the_worked_example_of_the_doc"),
    ("sales.refund_status", "sales.tests.test_figures.NewSingleFunctionTests.test_the_worked_example_of_the_doc"),
    ("sales.outstanding_balance", "sales.tests.test_figures.NewSingleFunctionTests.test_the_worked_example_of_the_doc"),
    ("sales.payment_status", "sales.tests.test_figures.NewSingleFunctionTests.test_the_worked_example_of_the_doc"),
    ("sales.opening_balance_paid", "sales.tests.test_figures.OpeningBalanceFigureTests.test_bulk_equals_the_single_record_functions"),
    ("sales.opening_balance_outstanding", "sales.tests.test_figures.OpeningBalanceFigureTests.test_bulk_equals_the_single_record_functions"),
    ("sales.opening_balance_payment_status", "sales.tests.test_figures.OpeningBalanceFigureTests.test_bulk_equals_the_single_record_functions"),
    ("sales.customer_sales_totals", "sales.tests.test_figures.CustomerSalesTotalsTests.test_bulk_equals_the_single_record_function"),
    ("sales.sale_figures", "sales.tests.test_figures.SaleFigureTests.test_fixed_figures"),
    ("sales.opening_balance_figures", "sales.tests.test_figures.OpeningBalanceFigureTests.test_fixed_figures"),
    ("sales.returned_quantity_many", "sales.tests.test_figures.ReturnQuantityTests.test_fixed_figures"),
    ("sales.returnable_quantity_many", "sales.tests.test_figures.ReturnQuantityTests.test_fixed_figures"),
    ("sales.customer_sales_totals_many", "sales.tests.test_figures.CustomerSalesTotalsTests.test_fixed_figures"),
    ("finance.account_current_balance", "finance.tests.test_figures.AccountBalanceTests.test_bulk_equals_the_single_record_function"),
    ("finance.sale_amount_paid", "finance.tests.test_figures.SalePaymentTotalsTests.test_bulk_equals_the_single_record_functions"),
    ("finance.sale_amount_refunded", "finance.tests.test_figures.SalePaymentTotalsTests.test_bulk_equals_the_single_record_functions"),
    ("finance.opening_balance_amount_paid", "finance.tests.test_figures.OpeningBalancePaidTests.test_bulk_equals_the_single_record_function"),
    ("finance.account_current_balance_many", "finance.tests.test_figures.AccountBalanceTests.test_fixed_figures"),
    ("finance.sale_payment_totals_many", "finance.tests.test_figures.SalePaymentTotalsTests.test_fixed_figures"),
    ("finance.opening_balance_amount_paid_many", "finance.tests.test_figures.OpeningBalancePaidTests.test_fixed_figures"),
    ("finance.account_lowest_balance_since", "finance.tests.test_refunds.SelectorTests.test_money_in_and_out_on_the_same_day_nets_out"),
    ("finance.sale_lowest_net_paid_since", "finance.tests.test_refunds.SelectorTests.test_lowest_net_paid_leaves_out_voided_rows_and_other_sales"),
    ("crm.customer_figures", "crm.tests.test_figures.CustomerFigureTests.test_fixed_figures"),
    ("crm.customer_figures_many", "crm.tests.test_figures.CustomerFigureTests.test_fixed_figures"),
)

NOT_FIGURES = {
    "crm.customer_list": "a filtered, paged list of rows",
    "crm.get_customer": "a lookup",
    "farm.return_quarantine_start": "finds a record",
    "farm.movement_counts": "counts rows for the integrity check",
    "farm.get_product": "a lookup",
    "farm.get_batch": "a lookup",
    "farm.earliest_batch_activity": "finds a date, for the start-date rule",
    "farm.product_list": "a filtered, paged list of rows",
    "farm.product_detail": "a lookup",
    "farm.product_choices": "a list for a picker",
    "farm.batch_list": "a filtered, paged list of rows",
    "farm.batch_detail": "a lookup",
    "farm.batch_movements": "a paged list of ledger rows",
    "farm.quarantine_incidents": "a paged list; 'remaining' comes from quarantine_remaining_many",
    "farm.get_quarantine_incident": "a lookup",
    "farm.batch_mortality": "a paged list of rows",
    "farm.get_mortality": "a lookup",
    "farm.movement_batch_id": "a lookup",
    "farm.open_quarantine_incidents": "a list for a picker; 'remaining' comes from quarantine_remaining_many",
    "farm.integrity_problems": "the integrity check (step 24)",
    "sales.batch_has_confirmed_sale": "a yes/no fact",
    "sales.get_sale": "a lookup",
    "sales.get_opening_balance": "a lookup",
    "sales.integrity_problems": "the integrity check (step 24)",
    "finance.lock_date": "a stored fact",
    "finance.account_has_transactions": "a yes/no fact",
    "finance.payment_dates": "lists rows for the integrity check",
    "finance.integrity_problems": "the integrity check (step 24)",
    "crm.customer_exists": "a yes/no fact",
    "crm.integrity_problems": "the integrity check (step 24)",
}


def public_selector_functions():
    names = set()
    for app in APPS:
        module = importlib.import_module(f"{app}.selectors")
        for name, function in inspect.getmembers(module, inspect.isfunction):
            if not name.startswith("_") and function.__module__ == module.__name__:
                names.add(f"{app}.{name}")
    return names


class EveryFigureIsPinnedTests(SimpleTestCase):
    def test_every_public_selector_is_a_pinned_figure_or_a_named_non_figure(self):
        pinned = {name for name, _ in FIGURES}
        self.assertFalse(pinned & set(NOT_FIGURES), "a function is on both lists")
        missing = public_selector_functions() - pinned - set(NOT_FIGURES)
        self.assertEqual(
            missing, set(), "add each of these to FIGURES (with its test) or NOT_FIGURES"
        )

    def test_no_entry_names_a_function_that_is_gone(self):
        known = public_selector_functions()
        for name in [n for n, _ in FIGURES] + list(NOT_FIGURES):
            self.assertIn(name, known)

    def test_each_pinned_test_exists_and_asserts_something(self):
        for name, test in FIGURES:
            with self.subTest(figure=name):
                module_name, class_name, method_name = test.rsplit(".", 2)
                module = importlib.import_module(module_name)
                method = getattr(getattr(module, class_name), method_name)
                source = inspect.getsource(method)
                self.assertTrue(
                    re.search(r"assert(Equal|Is|True|False|Raises|Dict|List|Count)", source),
                    f"{test} does not assert anything",
                )
