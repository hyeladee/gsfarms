"""
Step 25: a random-sequence test of the stock and money rules.

A seeded generator runs many random operations through the services: valid
ones, and ones that break a rule on purpose (too many birds, too much money,
wrong state). Each call must either work or be refused with one of the typed
errors, and a refused call must write nothing. After every few calls the
invariants must hold, and at the end `check_integrity` must find no problem.

A failure prints the seed and the step, so it can be replayed:

    GSF_RANDOM_SEEDS=1 GSF_RANDOM_START=17 GSF_RANDOM_OPS=60 \\
        python manage.py test web.tests.test_random_sequence

The normal run is short. For a long run, set GSF_RANDOM_SEEDS (how many seeds)
and GSF_RANDOM_OPS (operations per seed) higher, for example 200 and 400.
"""

import os
from datetime import timedelta
import random
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.db import transaction
from django.db.models import Sum
from django.test import TestCase

from audit.models import AuditLog
from audit.services import CREATE, log_event
from common.dates import today
from common.errors import Conflict, NotFound, ValidationFailed
from crm import selectors as crm_selectors
from crm import services as crm_services
from crm.shapes import CustomerData
from farm import selectors as farm_selectors
from farm import services as farm_services
from farm.models import Batch, BirdMovement, MortalityRecord, QuarantineEvent
from finance import selectors as finance_selectors
from finance import services as finance_services
from finance.models import Expense, FinancialAccount, FinancialTransaction, Payment, Transfer
from finance.tests.testing import make_user
from sales import selectors as sales_selectors
from sales import services as sales_services
from sales.models import (
    CustomerOpeningBalance,
    Sale,
    SaleAdjustment,
    SaleItem,
    SaleReturn,
)
from sales.shapes import ReturnLine
from users import roles
from users.models import User

D = Decimal
DAY = timedelta(days=1)
SEEDS = int(os.environ.get("GSF_RANDOM_SEEDS", "3"))
FIRST_SEED = int(os.environ.get("GSF_RANDOM_START", "1"))
OPERATIONS = int(os.environ.get("GSF_RANDOM_OPS", "120"))
CHECK_EVERY = 5

REFUSALS = (ValidationFailed, Conflict, NotFound)
WATCHED = (
    AuditLog, BirdMovement, QuarantineEvent, MortalityRecord, FinancialTransaction,
    Payment, Expense, Transfer, Sale, SaleItem, SaleReturn, SaleAdjustment,
    CustomerOpeningBalance,
)


class RandomSequenceTests(TestCase):
    # Operations that must succeed at least once over the whole run, or the
    # test would pass without ever exercising them.
    MUST_WORK = (
        "confirm_sale", "record_customer_payment", "record_refund", "record_return",
        "record_sale_adjustment", "quarantine_stock", "release_quarantine",
        "record_mortality", "record_expense", "execute_transfer", "void_payment",
        "record_opening_balance", "record_opening_balance_payment",
    )

    def test_random_operations_keep_every_rule(self):
        self.worked, self.refused_count = {}, {}
        for seed in range(FIRST_SEED, FIRST_SEED + SEEDS):
            with self.subTest(seed=seed):
                self.run_seed(seed)
        if OPERATIONS * SEEDS >= 300:
            for name in self.MUST_WORK:
                self.assertGreater(self.worked.get(name, 0), 0, f"{name} never worked")
            # And rules were really hit: some calls were refused.
            self.assertGreater(sum(self.refused_count.values()), 0)

    # --- one run -------------------------------------------------------------

    def run_seed(self, seed):
        with transaction.atomic():
            sid = transaction.savepoint()
            try:
                self.build_world(seed)
                for step in range(1, OPERATIONS + 1):
                    self.step = step
                    self.rng.choice(self.operations)()
                    if step % CHECK_EVERY == 0:
                        self.check_invariants()
                self.check_invariants()
                self.check_integrity()
            finally:
                transaction.savepoint_rollback(sid)

    def fail_context(self):
        return f"seed {self.seed}, step {self.step}"

    def build_world(self, seed):
        self.seed, self.step = seed, 0
        self.rng = random.Random(seed)
        call_command("setup_roles", stdout=StringIO())
        self.today = today()
        name = f"u{seed}"
        self.admin = make_user(f"admin{name}", roles.ADMIN)
        self.product = farm_services.create_product(f"Broiler {name}", self.admin)
        self.batches = [
            farm_services.create_batch(
                self.product.pk, f"B-{seed}-{i}", qty, self.today - 10 * DAY, self.admin
            )
            for i, qty in enumerate((300, 120), 1)
        ]
        self.customers = [
            crm_services.create_customer(CustomerData(name=f"Cust {seed} {n}"), self.admin)
            for n in "ABC"
        ]
        self.accounts = [
            finance_services.create_financial_account(
                f"Acct {seed} {kind}", kind, D(opening), self.admin,
                opening_date=self.today - 10 * DAY,
            )
            for kind, opening in (("BANK", "500.00"), ("CASH", "0"))
        ]
        self.operations = [
            self.op_sale, self.op_sale, self.op_sale, self.op_payment, self.op_payment,
            self.op_refund, self.op_cancel, self.op_return, self.op_adjustment,
            self.op_quarantine, self.op_release, self.op_mortality, self.op_stock_correction,
            self.op_expense, self.op_transfer, self.op_opening_balance, self.op_opening_payment,
            self.op_void_payment, self.op_void_return, self.op_void_adjustment,
            self.op_void_mortality, self.op_void_expense, self.op_void_transfer,
            self.op_void_opening_balance,
        ]

    # --- calling a service ---------------------------------------------------

    def counts(self):
        return [model.objects.count() for model in WATCHED]

    def attempt(self, function, *args, **kwargs):
        """Run a service. A refusal must be typed and must write nothing."""
        before = self.counts()
        try:
            result = function(*args, **kwargs)
            self.worked[function.__name__] = self.worked.get(function.__name__, 0) + 1
            return result
        except REFUSALS:
            self.refused_count[function.__name__] = self.refused_count.get(function.__name__, 0) + 1
            self.assertEqual(
                self.counts(), before,
                f"{self.fail_context()}: {function.__name__} refused but wrote",
            )
            return None

    # --- picking things --------------------------------------------------------

    def pick(self, queryset):
        ids = list(queryset.values_list("pk", flat=True))
        return self.rng.choice(ids) if ids else None

    def money(self, upto=3000):
        return D(self.rng.randint(1, upto * 100)) / 100

    def account(self):
        return self.rng.choice(self.accounts)

    def sometimes(self, chance=0.15):
        return self.rng.random() < chance

    # --- operations ------------------------------------------------------------

    def op_sale(self):
        customer = self.rng.choice(self.customers)
        draft = sales_services.create_draft_sale(customer.pk, self.admin)
        for _ in range(self.rng.randint(1, 3)):
            batch = self.rng.choice(self.batches)
            qty = self.rng.randint(1, 60)
            self.attempt(
                sales_services.add_sale_item, draft.pk, self.product.pk, batch.pk,
                qty, self.money(500), self.admin,
            )
        if self.sometimes(0.2):
            self.attempt(sales_services.update_draft_sale, draft.pk,
                         {"discount": self.money(400)}, self.admin)
        if not self.sometimes(0.15):
            self.attempt(sales_services.confirm_sale, draft.pk, self.admin)

    def op_cancel(self):
        sale = self.pick(Sale.objects.all())
        if sale:
            self.attempt(sales_services.cancel_sale, sale, "random cancel", self.admin)

    def op_payment(self):
        sale = self.pick(Sale.objects.filter(status="CONFIRMED"))
        if sale:
            owed = sales_selectors.outstanding_balance(sale)
            amount = owed if self.sometimes(0.3) and owed > 0 else self.money(1500)
            account = self.account()
            self.attempt(
                finance_services.record_customer_payment, sale, amount, account.pk,
                account.type, self.admin,
            )

    def op_refund(self):
        sale = self.pick(Sale.objects.filter(status="CONFIRMED"))
        if sale:
            paid = sales_selectors.net_paid(sale)
            amount = min(paid, self.money(800)) if paid > 0 and not self.sometimes(0.2) else self.money(800)
            account = self.account()
            self.attempt(
                finance_services.record_refund, sale, amount, account.pk, account.type, self.admin
            )

    def op_return(self):
        item = self.pick(SaleItem.objects.filter(sale__status="CONFIRMED"))
        if item:
            sale = SaleItem.objects.get(pk=item).sale_id
            self.attempt(
                sales_services.record_return, sale, [ReturnLine(item, self.rng.randint(1, 8))],
                None, "random return", self.admin,
            )

    def op_adjustment(self):
        sale = self.pick(Sale.objects.filter(status="CONFIRMED"))
        if sale:
            owed = sales_selectors.outstanding_balance(sale)
            amount = min(owed, self.money(500)) if owed > 0 and not self.sometimes(0.2) else self.money(500)
            self.attempt(
                sales_services.record_sale_adjustment, sale, amount,
                self.rng.choice(["DISCOUNT", "DAMAGE_WAIVED", "OTHER"]), "random", self.admin,
            )

    def op_quarantine(self):
        batch = self.rng.choice(self.batches)
        self.attempt(
            farm_services.quarantine_stock, batch.pk, self.rng.randint(1, 25),
            f"random sickness {self.step}", self.admin,
        )

    def op_release(self):
        start = self.pick(QuarantineEvent.objects.filter(type="START"))
        if start:
            self.attempt(farm_services.release_quarantine, start, self.rng.randint(1, 10), self.admin)

    def op_mortality(self):
        batch = self.rng.choice(self.batches)
        from_quarantine = None
        if self.sometimes(0.4):
            from_quarantine = self.pick(
                QuarantineEvent.objects.filter(type="START", batch=batch)
            )
        self.attempt(
            farm_services.record_mortality, batch.pk, self.rng.randint(1, 10), None,
            self.admin, from_quarantine_id=from_quarantine,
        )

    def op_stock_correction(self):
        batch = self.rng.choice(self.batches)
        self.attempt(
            farm_services.adjust_stock, batch.pk, self.rng.randint(-15, 15) or 1,
            f"recount {self.step}", self.admin,
        )

    def op_expense(self):
        account = self.account()
        self.attempt(
            finance_services.record_expense, self.money(900), account.pk,
            self.rng.choice(["FEED", "HEALTH", "RENT"]), self.admin,
        )

    def op_transfer(self):
        first, second = self.rng.sample(self.accounts, 2)
        self.attempt(
            finance_services.execute_transfer, first.pk, second.pk, self.money(900), self.admin
        )

    def op_opening_balance(self):
        customer = self.rng.choice(self.customers)
        self.attempt(
            sales_services.record_opening_balance, customer.pk, self.money(2000),
            "Excel balance", self.admin,
        )

    def op_opening_payment(self):
        balance = self.pick(CustomerOpeningBalance.objects.filter(status="POSTED"))
        if balance:
            owed = sales_selectors.opening_balance_outstanding(balance)
            amount = owed if self.sometimes(0.3) and owed > 0 else self.money(1200)
            account = self.account()
            self.attempt(
                finance_services.record_opening_balance_payment, balance, amount,
                account.pk, account.type, self.admin,
            )

    def op_void_payment(self):
        payment = self.pick(Payment.objects.filter(status="POSTED"))
        if payment:
            self.attempt(finance_services.void_payment, payment, "random void", self.admin)

    def op_void_return(self):
        item = self.pick(SaleReturn.objects.filter(status="POSTED"))
        if item:
            self.attempt(sales_services.void_return, item, "random void", self.admin)

    def op_void_adjustment(self):
        item = self.pick(SaleAdjustment.objects.filter(status="POSTED"))
        if item:
            self.attempt(sales_services.void_sale_adjustment, item, "random void", self.admin)

    def op_void_mortality(self):
        item = self.pick(MortalityRecord.objects.filter(status="POSTED"))
        if item:
            self.attempt(farm_services.void_mortality, item, "random void", self.admin)

    def op_void_expense(self):
        item = self.pick(Expense.objects.filter(status="POSTED"))
        if item:
            self.attempt(finance_services.void_expense, item, "random void", self.admin)

    def op_void_transfer(self):
        item = self.pick(Transfer.objects.filter(status="POSTED"))
        if item:
            self.attempt(finance_services.void_transfer, item, "random void", self.admin)

    def op_void_opening_balance(self):
        item = self.pick(CustomerOpeningBalance.objects.filter(status="POSTED"))
        if item:
            self.attempt(sales_services.void_opening_balance, item, "random void", self.admin)

    # --- invariants ------------------------------------------------------------

    def check_invariants(self):
        context = self.fail_context()
        batch_ids = [b.pk for b in self.batches]
        figures = farm_selectors.batch_figures(batch_ids)
        for batch_id in batch_ids:
            live = farm_selectors.live_quantity(batch_id)
            quarantined = farm_selectors.quarantined_quantity(batch_id)
            available = farm_selectors.available_quantity(batch_id)
            moved = BirdMovement.objects.filter(batch_id=batch_id).aggregate(t=Sum("quantity"))["t"] or 0
            self.assertEqual(live, moved, f"{context}: live is the sum of movements")
            self.assertGreaterEqual(live, 0, f"{context}: live stock below zero")
            self.assertGreaterEqual(quarantined, 0, f"{context}: quarantine below zero")
            self.assertGreaterEqual(available, 0, f"{context}: available below zero")
            self.assertEqual(available, live - quarantined, context)
            bundle = figures[batch_id]
            self.assertEqual(
                (bundle.live_quantity, bundle.quarantined_quantity, bundle.available_quantity),
                (live, quarantined, available), f"{context}: bulk equals single",
            )
        voided_money = (
            Payment.objects.filter(status="VOIDED").exists()
            or Expense.objects.filter(status="VOIDED").exists()
            or Transfer.objects.filter(status="VOIDED").exists()
        )
        accounts = finance_selectors.account_current_balance_many([a.pk for a in self.accounts])
        for account in FinancialAccount.objects.filter(pk__in=[a.pk for a in self.accounts]):
            totals = {
                row["direction"]: row["t"]
                for row in FinancialTransaction.objects.filter(account=account)
                .values("direction").annotate(t=Sum("amount"))
            }
            expected = account.opening_balance + totals.get("IN", D("0")) - totals.get("OUT", D("0"))
            balance = finance_selectors.account_current_balance(account.pk)
            self.assertEqual(balance, expected, f"{context}: balance is the sum of its ledger")
            self.assertEqual(accounts[account.pk], balance, f"{context}: bulk equals single")
            if balance < 0:
                self.assertTrue(voided_money, f"{context}: overdrawn without any void")
        sale_ids = list(Sale.objects.values_list("pk", flat=True))
        sale_bundles = sales_selectors.sale_figures(sale_ids)
        for sale_id in sale_ids:
            bundle = sale_bundles[sale_id]
            self.assertEqual(bundle.outstanding_balance, sales_selectors.outstanding_balance(sale_id),
                             f"{context}: sale {sale_id} bulk equals single")
            self.assertEqual(bundle.net_paid, sales_selectors.net_paid(sale_id), context)
            self.assertGreaterEqual(bundle.outstanding_balance, 0, f"{context}: sale {sale_id} owes below zero")
            self.assertLessEqual(bundle.amount_refunded, bundle.amount_paid, f"{context}: sale {sale_id} refunded too much")
        customers = crm_selectors.customer_figures_many([c.pk for c in self.customers])
        for customer in self.customers:
            self.assertEqual(
                customers[customer.pk], crm_selectors.customer_figures(customer.pk),
                f"{context}: customer bulk equals single",
            )
            self.assertGreaterEqual(customers[customer.pk].outstanding_balance, 0, context)

    def check_integrity(self):
        with transaction.atomic():
            for user in User.objects.exclude(
                pk__in=AuditLog.objects.filter(entity_type="USER", action="CREATE").values("entity_id")
            ):
                log_event(self.admin, CREATE, user)
        out = StringIO()
        try:
            call_command("check_integrity", stdout=out)
        except Exception as error:
            self.fail(f"{self.fail_context()}: {error}\n{out.getvalue()}")
