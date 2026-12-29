"""
Step 25: the V1 completion test of architecture doc §10, run end to end.

One test walks the 41 steps in order through the services, across every app.
Each figure in the doc's brackets is checked, each "Refused" step is checked
for its error type and code and for writing nothing at all, and each success is
checked for an audit entry. The steps are numbered as in §10 so a failure
message names the step.

Two parts of §10 are not code yet and are left out on purpose: the revenue and
expense *reports* (steps 12, 22, 23, 29, 33, 35, 37 and 41 mention them; the
ledger entries behind them are checked instead).
"""

import datetime
from decimal import Decimal
from io import StringIO

from django.contrib import admin
from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db.transaction import atomic
from django.test import RequestFactory, TestCase, override_settings

from audit.models import AuditLog
from audit.services import CREATE, log_event
from common.dates import today
from common.errors import Conflict, ValidationFailed
from common.models import ImmutableRowError
from crm import selectors as crm_selectors
from crm import services as crm_services
from crm.shapes import CustomerData
from farm import selectors as farm_selectors
from farm import services as farm_services
from farm.models import BirdMovement, MortalityRecord, QuarantineEvent
from finance import selectors as finance_selectors
from finance import services as finance_services
from finance.models import Expense, FinancialTransaction, Payment, Transfer
from finance.tests.testing import make_user as bare_user
from sales import selectors as sales_selectors
from sales import services as sales_services
from sales.models import CustomerOpeningBalance, Sale, SaleAdjustment, SaleItem, SaleReturn
from sales.shapes import ReturnLine
from users import roles
from users import services as user_services
from users.models import User
from users.shapes import UserChanges, UserData


def make_user(username, *role_names, by=None):
    """A user made the way the setup command and create_user make one: the
    CREATE entry is written at creation (the first Admin records itself)."""
    user = bare_user(username, *role_names)
    with atomic():
        log_event(by or user, CREATE, user)
    return user

D = Decimal
DAY = datetime.timedelta(days=1)

# Every table a refused step must leave alone.
WATCHED = (
    AuditLog,
    BirdMovement,
    QuarantineEvent,
    MortalityRecord,
    FinancialTransaction,
    Payment,
    Expense,
    Transfer,
    Sale,
    SaleItem,
    SaleReturn,
    SaleAdjustment,
    CustomerOpeningBalance,
)


class Acceptance(TestCase):
    """§10 as one story. Run it with: manage.py test ops.tests.test_acceptance"""

    # --- helpers -----------------------------------------------------------

    def counts(self):
        return [model.objects.count() for model in WATCHED]

    def audits(self):
        return AuditLog.objects.count()

    def ok(self, step, function, *args, **kwargs):
        """A successful call must write at least one audit entry."""
        before = self.audits()
        result = function(*args, **kwargs)
        self.assertGreater(self.audits(), before, f"step {step}: no audit entry")
        return result

    def refused(self, step, error, code, function, *args, **kwargs):
        """A refused call has the right type and code, and writes nothing."""
        before = self.counts()
        with self.assertRaises(error, msg=f"step {step}") as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, f"step {step}")
        self.assertEqual(self.counts(), before, f"step {step}: a refused call wrote")

    def eq(self, step, actual, expected, what=""):
        self.assertEqual(actual, expected, f"step {step} {what}".strip())

    def birds(self, batch=None):
        batch = batch or self.batch
        return (
            farm_selectors.live_quantity(batch.pk),
            farm_selectors.quarantined_quantity(batch.pk),
            farm_selectors.available_quantity(batch.pk),
        )

    def bank_balance(self):
        return finance_selectors.account_current_balance(self.bank.pk)

    def cash_balance(self):
        return finance_selectors.account_current_balance(self.cash.pk)

    def voided_in_audit(self, entity_type, entity_id):
        return AuditLog.objects.filter(
            entity_type=entity_type, entity_id=entity_id, action="VOID"
        ).exists()

    def figures(self, sale):
        return sales_selectors.sale_figures([sale.pk])[sale.pk]

    def confirmed(self, customer, batch, qty, price, user=None, date=None):
        draft = sales_services.create_draft_sale(customer.pk, self.staff)
        sales_services.add_sale_item(
            draft.pk, self.product.pk, batch.pk, qty, D(price), self.staff
        )
        return sales_services.confirm_sale(draft.pk, user or self.manager, date)

    # --- the world ---------------------------------------------------------

    def setUp(self):
        call_command("setup_roles", stdout=StringIO())
        self.today = today()
        self.admin = make_user("admin", roles.ADMIN)
        self.manager = make_user("salesmanager", roles.SALES_MANAGER, by=self.admin)
        self.staff = make_user("salesstaff", roles.SALES_STAFF, by=self.admin)
        self.accountant = make_user("accountant", roles.ACCOUNTANT, by=self.admin)
        self.farm_staff = make_user("farmstaff", roles.FARM_STAFF, by=self.admin)
        self.viewer = make_user("viewer", roles.VIEWER, by=self.admin)
        self.bank = finance_services.create_financial_account(
            "Bank", "BANK", D("0"), self.accountant, opening_date=self.today - 20 * DAY
        )
        self.cash = finance_services.create_financial_account(
            "Cash", "CASH", D("0"), self.accountant, opening_date=self.today - 20 * DAY
        )

    # --- the story ---------------------------------------------------------

    def test_the_whole_scenario(self):
        self.steps_1_to_6()
        self.steps_7_to_13()
        self.steps_14_to_21()
        self.steps_22_to_28()
        self.steps_29_to_32()
        self.steps_33_to_37()
        self.step_38()
        self.extras()
        self.step_41()
        self.steps_39_and_40()

    def steps_1_to_6(self):
        self.customer = self.ok(
            1, crm_services.create_customer, CustomerData(name="Ada"), self.admin
        )
        self.product = self.ok(1, farm_services.create_product, "Broiler", self.admin)
        self.batch = self.ok(
            2,
            farm_services.create_batch,
            self.product.pk,
            "B-001",
            1000,
            self.today - 10 * DAY,
            self.admin,
        )
        self.eq(2, self.birds(), (1000, 0, 1000))
        initial = BirdMovement.objects.get(batch=self.batch)
        self.eq(2, (initial.type, initial.quantity), ("PLACEMENT", 1000))

        self.ok(3, farm_services.quarantine_stock, self.batch.pk, 20, "sick birds", self.admin)
        self.eq(3, self.birds(), (1000, 20, 980))
        self.ok(4, farm_services.record_mortality, self.batch.pk, 5, None, self.admin)
        self.eq(4, self.birds(), (995, 20, 975))

        self.sale = self.confirmed(self.customer, self.batch, 100, "4500.00")
        self.item = SaleItem.objects.get(sale=self.sale)
        self.eq(5, self.birds(), (895, 20, 875))
        self.eq(5, sales_selectors.total(self.sale.pk), D("450000.00"))

        self.pay200 = self.ok(
            6,
            finance_services.record_customer_payment,
            self.sale.pk,
            D("200000.00"),
            self.bank.pk,
            "BANK",
            self.staff,
        )
        self.eq(6, sales_selectors.outstanding_balance(self.sale.pk), D("250000.00"))
        self.eq(6, sales_selectors.payment_status(self.sale.pk), "PARTIAL")
        self.eq(6, self.bank_balance(), D("200000.00"))

    def steps_7_to_13(self):
        self.refused(
            7, Conflict, "sale_has_payments", sales_services.cancel_sale,
            self.sale.pk, "changed mind", self.manager,
        )
        self.return8 = self.ok(
            8,
            sales_services.record_return,
            self.sale.pk,
            [ReturnLine(self.item.pk, 10)],
            None,
            "Sick on arrival",
            self.manager,
        )
        self.eq(8, self.birds(), (905, 30, 875))
        self.eq(8, sales_selectors.return_status(self.sale.pk), "PARTIAL")

        return_item = self.return8.items.get()
        self.start8 = farm_selectors.return_quarantine_start(return_item.pk)
        self.ok(9, farm_services.release_quarantine, self.start8, 6, self.admin)
        self.eq(9, self.birds(), (905, 24, 881))
        self.ok(
            10, farm_services.record_mortality, self.batch.pk, 4, None, self.admin,
            from_quarantine_id=self.start8,
        )
        self.eq(10, self.birds(), (901, 20, 881))

        refund = self.ok(
            11,
            finance_services.record_refund,
            self.sale.pk,
            D("20000.00"),
            self.bank.pk,
            "BANK",
            self.accountant,
        )
        figures = self.figures(self.sale)
        self.eq(11, (figures.amount_paid, figures.amount_refunded, figures.net_paid),
                (D("200000.00"), D("20000.00"), D("180000.00")))
        self.eq(11, figures.effective_total, D("430000.00"))
        self.eq(11, figures.outstanding_balance, D("250000.00"))
        self.eq(11, (self.bank_balance(), figures.refund_status), (D("180000.00"), "PARTIAL"))

        voided = self.ok(
            12, finance_services.void_payment, refund.pk, "wrong amount", self.accountant
        )
        figures = self.figures(self.sale)
        self.eq(12, (figures.amount_refunded, figures.net_paid, figures.effective_total),
                (D("0.00"), D("200000.00"), D("450000.00")))
        self.eq(12, (figures.refund_status, self.bank_balance()), ("NONE", D("200000.00")))
        self.assertTrue(self.voided_in_audit("PAYMENT", voided.pk), "step 12: no VOID entry")
        original = voided.financial_transaction
        reversal = FinancialTransaction.objects.get(reverses=original)
        self.eq(12, (original.direction, original.amount, original.date),
                ("OUT", D("20000.00"), self.today))
        self.eq(12, (reversal.type, reversal.direction, reversal.amount, reversal.date),
                ("REVERSAL", "IN", D("20000.00"), self.today))

        self.ok(
            13, finance_services.record_refund, self.sale.pk, D("15000.00"),
            self.bank.pk, "BANK", self.accountant,
        )
        figures = self.figures(self.sale)
        self.eq(13, (figures.net_paid, figures.effective_total, figures.outstanding_balance),
                (D("185000.00"), D("435000.00"), D("250000.00")))
        self.eq(13, self.bank_balance(), D("185000.00"))

    def steps_14_to_21(self):
        self.refused(
            14, Conflict, "refund_exceeds_paid", finance_services.record_refund,
            self.sale.pk, D("200000.00"), self.bank.pk, "BANK", self.accountant,
        )
        self.refused(
            15, Conflict, "void_exceeds_net_paid", finance_services.void_payment,
            self.pay200.pk, "mistake", self.accountant,
        )
        self.refused(
            16, Conflict, "quarantine_touched", sales_services.void_return,
            self.return8.pk, "mistake", self.manager,
        )

        second = self.ok(
            17, sales_services.record_return, self.sale.pk, [ReturnLine(self.item.pk, 5)],
            None, "More sick birds", self.manager,
        )
        self.eq(17, self.birds(), (906, 25, 881))
        self.ok(17, sales_services.void_return, second.pk, "typed twice", self.manager)
        self.eq(17, self.birds(), (901, 20, 881))
        self.eq(17, sales_selectors.returned_quantity(self.item.pk), 10)
        self.second_return = second

        self.adjustment = self.ok(
            18, sales_services.record_sale_adjustment, self.sale.pk, D("45000.00"),
            "RETURNED_BIRDS", "10 birds at 4,500", self.manager,
            sale_return_id=self.return8.pk,
        )
        figures = self.figures(self.sale)
        self.eq(18, (figures.amount_adjusted, figures.effective_total, figures.net_paid,
                     figures.outstanding_balance),
                (D("45000.00"), D("390000.00"), D("185000.00"), D("205000.00")))
        self.eq(18, self.bank_balance(), D("185000.00"), "(no money moved)")

        self.refused(
            19, Conflict, "adjustment_exceeds_balance", sales_services.record_sale_adjustment,
            self.sale.pk, D("250000.00"), "OTHER", "too much", self.manager,
        )
        self.refused(
            20, Conflict, "return_voided", sales_services.record_sale_adjustment,
            self.sale.pk, D("5000.00"), "RETURNED_BIRDS", "voided return", self.manager,
            sale_return_id=self.second_return.pk,
        )
        voided = self.ok(
            21, sales_services.void_sale_adjustment, self.adjustment.pk, "wrong", self.manager
        )
        figures = self.figures(self.sale)
        self.eq(21, (figures.outstanding_balance, figures.effective_total,
                     figures.amount_adjusted),
                (D("250000.00"), D("435000.00"), D("0.00")))
        self.eq(21, SaleAdjustment.objects.get(pk=voided.pk).status, "VOIDED")
        self.assertTrue(self.voided_in_audit("SALE_ADJUSTMENT", voided.pk), "step 21: no VOID")

    def steps_22_to_28(self):
        expense = self.ok(
            22, finance_services.record_expense, D("10000.00"), self.bank.pk, "FEED", self.accountant
        )
        self.eq(22, self.bank_balance(), D("175000.00"))
        self.ok(22, finance_services.void_expense, expense.pk, "typed twice", self.accountant)
        self.eq(22, self.bank_balance(), D("185000.00"))
        entries = FinancialTransaction.objects.filter(
            pk__in=[expense.financial_transaction_id]
        ) | FinancialTransaction.objects.filter(reverses=expense.financial_transaction)
        self.eq(22, sorted((t.direction, t.amount) for t in entries),
                [("IN", D("10000.00")), ("OUT", D("10000.00"))], "(expense and reversal)")
        self.assertTrue(self.voided_in_audit("EXPENSE", expense.pk), "step 22: no VOID")

        transfer = self.ok(
            23, finance_services.execute_transfer, self.bank.pk, self.cash.pk,
            D("50000.00"), self.accountant,
        )
        self.eq(23, (self.bank_balance(), self.cash_balance()), (D("135000.00"), D("50000.00")))
        self.ok(23, finance_services.void_transfer, transfer.pk, "wrong", self.accountant)
        self.eq(23, (self.bank_balance(), self.cash_balance()), (D("185000.00"), D("0.00")))
        self.assertTrue(self.voided_in_audit("TRANSFER", transfer.pk), "step 23: no VOID")
        self.eq(23, Payment.objects.filter(
            financial_transaction__type__in=["TRANSFER_OUT", "TRANSFER_IN"]).count(), 0)

        draft = sales_services.create_draft_sale(self.customer.pk, self.staff)
        sales_services.add_sale_item(
            draft.pk, self.product.pk, self.batch.pk, 2, D("100.00"), self.staff
        )
        self.refused(
            24, ValidationFailed, "discount_too_large", sales_services.update_draft_sale,
            draft.pk, {"discount": D("500.00")}, self.staff,
        )
        sales_services.update_draft_sale(draft.pk, {"discount": D("200.00")}, self.staff)
        self.refused(
            24, Conflict, "sale_has_no_value", sales_services.confirm_sale,
            draft.pk, self.manager,
        )

        self.refused(
            25, ValidationFailed, "duplicate_item", sales_services.record_return,
            self.sale.pk, [ReturnLine(self.item.pk, 2), ReturnLine(self.item.pk, 2)],
            None, "twice", self.manager,
        )

        self.batch2 = self.ok(
            26, farm_services.create_batch, self.product.pk, "B-002", 100,
            self.today - 10 * DAY, self.admin,
        )
        incident = self.ok(
            26, farm_services.quarantine_stock, self.batch2.pk, 10, "sick", self.admin
        )
        self.refused(
            26, ValidationFailed, "invalid_quarantine", farm_services.record_mortality,
            self.batch.pk, 2, None, self.admin, from_quarantine_id=incident.pk,
        )

        mistake = self.ok(27, farm_services.record_mortality, self.batch.pk, 50, None, self.admin)
        self.eq(27, self.birds(), (851, 20, 831))
        self.ok(27, farm_services.void_mortality, mistake.pk, "typed wrong", self.admin)
        self.eq(27, self.birds(), (901, 20, 881))
        self.eq(27, MortalityRecord.objects.get(pk=mistake.pk).status, "VOIDED")
        self.eq(27, farm_selectors.mortality_rate(self.batch.pk), D("0.0090"),
                "(only the 5 and the 4 count)")

        self.refused(
            28, Conflict, "overdraft", finance_services.record_expense,
            D("500000.00"), self.bank.pk, "FEED", self.accountant,
        )
        self.refused(
            28, Conflict, "overdraft", finance_services.record_refund,
            self.sale.pk, D("1000.00"), self.cash.pk, "CASH", self.accountant,
        )
        self.refused(
            28, ValidationFailed, "same_account", finance_services.execute_transfer,
            self.bank.pk, self.bank.pk, D("10.00"), self.accountant,
        )

    def steps_29_to_32(self):
        sale2 = self.sale2 = self.confirmed(self.customer, self.batch, 5, "4500.00")
        self.eq(29, self.birds(), (896, 20, 876))
        self.ok(29, sales_services.cancel_sale, sale2.pk, "customer changed mind", self.manager)
        self.eq(29, self.birds(), (901, 20, 881))
        self.eq(29, sales_selectors.outstanding_balance(sale2.pk), D("0.00"))
        self.eq(29, sales_selectors.total(sale2.pk), D("22500.00"), "(the deduction)")

        before = Payment.objects.count(), self.audits()
        key = "11111111-1111-4111-8111-111111111111"
        args = (self.sale.pk, D("10000.00"), self.bank.pk, "BANK", self.staff)
        first = finance_services.record_customer_payment(*args, request_key=key)
        second = finance_services.record_customer_payment(*args, request_key=key)
        self.eq(30, first.pk, second.pk)
        self.eq(30, (Payment.objects.count(), self.audits()), (before[0] + 1, before[1] + 1))

        stopped = farm_services.create_batch(
            self.product.pk, "B-003", 50, self.today - 5 * DAY, self.admin, status="PLANNED"
        )
        draft = sales_services.create_draft_sale(self.customer.pk, self.staff)
        self.refused(
            31, Conflict, "batch_not_active", sales_services.add_sale_item,
            draft.pk, self.product.pk, stopped.pk, 1, D("100.00"), self.staff,
        )
        self.refused(
            31, Conflict, "insufficient_stock", sales_services.add_sale_item,
            draft.pk, self.product.pk, self.batch2.pk, 91, D("100.00"), self.staff,
        )
        line = sales_services.add_sale_item(
            draft.pk, self.product.pk, self.batch2.pk, 50, D("100.00"), self.staff
        )
        self.refused(
            31, Conflict, "insufficient_stock", sales_services.add_sale_item,
            draft.pk, self.product.pk, self.batch2.pk, 41, D("100.00"), self.staff,
        )
        # Other sales use up the batch, then even lowering the line is refused.
        self.confirmed(self.customer, self.batch2, 60, "100.00")
        self.refused(
            31, Conflict, "insufficient_stock", sales_services.update_sale_item,
            draft.pk, line.pk, {"quantity": 45}, self.staff,
        )
        sales_services.update_sale_item(draft.pk, line.pk, {"unit_price": D("120.00")}, self.staff)
        self.eq(31, SaleItem.objects.get(pk=line.pk).unit_price, D("120.00"))

        self.step_32()

    def step_32(self):
        movement = BirdMovement.objects.first()
        transaction = FinancialTransaction.objects.first()
        audit = AuditLog.objects.first()
        for row in (movement, transaction, audit):
            row.notes = "x" if hasattr(row, "notes") else None
            with self.assertRaises(ImmutableRowError, msg="step 32: save"):
                row.save()
            with self.assertRaises(ImmutableRowError, msg="step 32: delete"):
                row.delete()
        for model in (BirdMovement, FinancialTransaction, AuditLog, QuarantineEvent):
            with self.assertRaises(ImmutableRowError, msg=f"step 32: bulk update {model}"):
                model.objects.all().update(created_at=None)
            with self.assertRaises(ImmutableRowError, msg=f"step 32: bulk delete {model}"):
                model.objects.all().delete()
        request = RequestFactory().get("/admin/")
        request.user = User.objects.create_superuser("root", "root@example.com", "a-long-pass-123")
        with atomic():
            log_event(request.user, CREATE, request.user)
        for model in (BirdMovement, FinancialTransaction, AuditLog, QuarantineEvent):
            model_admin = admin.site._registry.get(model)
            if model_admin is None:
                continue
            self.assertFalse(model_admin.has_change_permission(request), f"step 32: {model}")
            self.assertFalse(model_admin.has_delete_permission(request), f"step 32: {model}")
            self.assertFalse(model_admin.has_add_permission(request), f"step 32: {model}")

    def steps_33_to_37(self):
        self.second_customer = crm_services.create_customer(
            CustomerData(name="Bola"), self.admin
        )
        revenue_before = FinancialTransaction.objects.count()
        stock_before = BirdMovement.objects.count()
        balance = self.ok(
            33, sales_services.record_opening_balance, self.second_customer.pk,
            D("120000.00"), "Excel balance", self.manager,
        )
        self.eq(33, crm_selectors.customer_figures(self.second_customer.pk).outstanding_balance,
                D("120000.00"))
        self.eq(33, (FinancialTransaction.objects.count(), BirdMovement.objects.count()),
                (revenue_before, stock_before), "(no money, no birds)")

        self.refused(
            34, Conflict, "opening_balance_exists", sales_services.record_opening_balance,
            self.second_customer.pk, D("10.00"), "again", self.manager,
        )
        self.refused(
            34, ValidationFailed, "not_positive", sales_services.record_opening_balance,
            self.second_customer.pk, D("0"), "none", self.manager,
        )

        before = self.bank_balance()
        pay = self.ok(
            35, finance_services.record_opening_balance_payment, balance.pk,
            D("50000.00"), self.bank.pk, "BANK", self.staff,
        )
        self.eq(35, sales_selectors.opening_balance_outstanding(balance.pk), D("70000.00"))
        self.eq(35, self.bank_balance(), before + D("50000.00"))

        self.refused(
            36, Conflict, "overpayment", finance_services.record_opening_balance_payment,
            balance.pk, D("80000.00"), self.bank.pk, "BANK", self.staff,
        )
        self.refused(
            36, Conflict, "opening_balance_has_payments", sales_services.void_opening_balance,
            balance.pk, "mistake", self.manager,
        )

        self.ok(37, finance_services.void_payment, pay.pk, "wrong", self.accountant)
        self.ok(37, sales_services.void_opening_balance, balance.pk, "entered twice", self.manager)
        self.eq(37, self.bank_balance(), before)
        self.eq(37, crm_selectors.customer_figures(self.second_customer.pk).outstanding_balance,
                D("0.00"))
        self.eq(37, CustomerOpeningBalance.objects.get(pk=balance.pk).status, "VOIDED")

    @override_settings(SITE_URL="https://farm.test")
    def step_38(self):
        # Two roles: exactly the union.
        both = make_user("both", roles.SALES_STAFF, roles.FARM_STAFF, by=self.admin)
        self.assertTrue(both.has_perm("sales.add_sale"), "step 38")
        self.assertTrue(both.has_perm("farm.record_mortality"), "step 38")
        self.assertFalse(both.has_perm("finance.add_expense"), "step 38")
        self.assertFalse(both.has_perm("users.manage_users"), "step 38")

        # The last Admin cannot lose the role or be deactivated.
        admin_role = Group.objects.get(name=roles.ADMIN)
        self.refused(
            38, Conflict, "last_admin", user_services.assign_user_permissions,
            self.admin.pk, admin_role.pk, "REMOVE", self.admin,
        )
        second_admin = make_user("admin2", roles.ADMIN, by=self.admin)
        self.refused(
            38, Conflict, "cannot_deactivate_self", user_services.deactivate_user,
            self.admin.pk, self.admin,
        )
        user_services.deactivate_user(second_admin.pk, self.admin)
        self.refused(
            38, Conflict, "last_admin", user_services.assign_user_permissions,
            self.admin.pk, admin_role.pk, "REMOVE", self.admin,
        )

        # Inviting.
        with self.captureOnCommitCallbacks(execute=True):
            invited = self.ok(
                38, user_services.create_user, UserData(username="Newbie", email="n@example.com"),
                self.admin,
            )
        self.eq(38, (invited.username, invited.is_active, invited.has_usable_password()),
                ("newbie", True, False))
        self.eq(38, invited.groups.count(), 0)
        self.eq(38, len(mail.outbox), 1)
        entry = AuditLog.objects.filter(entity_type="USER", entity_id=invited.pk).latest("pk")
        self.assertNotIn("password", str(entry.changed_values).lower(), "step 38")
        self.assertNotIn("http", str(entry.changed_values).lower(), "step 38 (no link)")
        self.refused(
            38, Conflict, "email_taken", user_services.create_user,
            UserData(username="other-name", email="N@example.com"), self.admin,
        )
        self.refused(
            38, Conflict, "username_taken", user_services.create_user,
            UserData(username="NEWBIE", email="x@example.com"), self.admin,
        )
        self.refused(
            38, ValidationFailed, "invalid_username", user_services.create_user,
            UserData(username="bad name!", email="y@example.com"), self.admin,
        )
        with self.assertRaises(PermissionDenied):
            user_services.create_user(UserData(username="z", email="z@example.com"), self.manager)
        self.refused(
            38, Conflict, "invite_pending", user_services.assign_user_permissions,
            invited.pk, Group.objects.get(name=roles.VIEWER).pk, "ADD", self.admin,
        )

        # Fixing a typo while the invite is pending, then accepting it.
        with self.captureOnCommitCallbacks(execute=True):
            user_services.update_user(
                invited.pk, UserChanges(username="newbee", email="newbee@example.com"), self.admin
            )
        self.eq(38, len(mail.outbox), 2)
        user_services.update_user(invited.pk, UserChanges(first_name="New"), self.admin)
        self.eq(38, len(mail.outbox), 2, "(a name change sends nothing)")
        invited.refresh_from_db()
        invited.set_password("a-long-password-123")
        invited.save()
        self.refused(
            38, Conflict, "invite_accepted", user_services.resend_invite, invited.pk, self.admin
        )
        self.refused(
            38, Conflict, "invite_accepted", user_services.update_user,
            invited.pk, UserChanges(username="again"), self.admin,
        )
        user_services.assign_user_permissions(
            invited.pk, Group.objects.get(name=roles.VIEWER).pk, "ADD", self.admin
        )
        self.assertIn(roles.VIEWER, [g.name for g in invited.groups.all()])

    def extras(self):
        """Rules next to §10's steps that its text does not spell out."""
        # Money, returns and adjustments need a confirmed sale: refused on a draft
        # and on a cancelled sale.
        draft = sales_services.create_draft_sale(self.customer.pk, self.staff)
        sales_services.add_sale_item(
            draft.pk, self.product.pk, self.batch.pk, 1, D("100.00"), self.staff
        )
        for label, target in (("draft", draft), ("cancelled", self.sale2)):
            self.refused(
                f"extra {label} payment", Conflict, "sale_not_confirmed",
                finance_services.record_customer_payment,
                target.pk, D("10.00"), self.bank.pk, "BANK", self.staff,
            )
            self.refused(
                f"extra {label} refund", Conflict, "sale_not_confirmed",
                finance_services.record_refund,
                target.pk, D("10.00"), self.bank.pk, "BANK", self.accountant,
            )
            item = SaleItem.objects.filter(sale=target).first()
            self.refused(
                f"extra {label} return", Conflict, "sale_not_confirmed",
                sales_services.record_return, target.pk, [ReturnLine(item.pk, 1)],
                None, "not allowed", self.manager,
            )
            self.refused(
                f"extra {label} adjustment", Conflict, "sale_not_confirmed",
                sales_services.record_sale_adjustment, target.pk, D("1.00"), "OTHER",
                "not allowed", self.manager,
            )

        # A batch that stopped being active cannot be sold from at confirmation.
        late_batch = farm_services.create_batch(
            self.product.pk, "B-005", 30, self.today - 5 * DAY, self.admin
        )
        waiting = sales_services.create_draft_sale(self.customer.pk, self.staff)
        sales_services.add_sale_item(
            waiting.pk, self.product.pk, late_batch.pk, 3, D("100.00"), self.staff
        )
        farm_services.change_batch_status(late_batch.pk, "CANCELLED", self.admin)
        self.refused(
            "extra batch", Conflict, "batch_not_active", sales_services.confirm_sale,
            waiting.pk, self.manager,
        )

        # A return with a linked adjustment cannot be voided until the adjustment is.
        third = self.ok(
            "extra return", sales_services.record_return, self.sale.pk,
            [ReturnLine(self.item.pk, 1)], None, "one more", self.manager,
        )
        linked = self.ok(
            "extra adjustment", sales_services.record_sale_adjustment, self.sale.pk,
            D("4500.00"), "RETURNED_BIRDS", "one bird", self.manager,
            sale_return_id=third.pk,
        )
        self.refused(
            "extra linked", Conflict, "adjustment_linked", sales_services.void_return,
            third.pk, "mistake", self.manager,
        )
        self.ok("extra", sales_services.void_sale_adjustment, linked.pk, "undo", self.manager)
        self.ok("extra", sales_services.void_return, third.pk, "undo", self.manager)
        self.eq("extra", self.birds(), (901, 20, 881), "(back as before)")

        # A refund cannot be dated before the money it gives back arrived.
        dated = self.confirmed(
            self.customer, self.batch2, 1, "100.00", date=self.today - 3 * DAY
        )
        finance_services.record_customer_payment(
            dated.pk, D("100.00"), self.bank.pk, "BANK", self.staff, date=self.today
        )
        self.refused(
            "extra refund date", Conflict, "refund_exceeds_paid",
            finance_services.record_refund, dated.pk, D("100.00"), self.bank.pk, "BANK",
            self.accountant, date=self.today - DAY,
        )

    def step_41(self):
        self.expense_date = self.today - 3 * DAY
        early = finance_services.create_financial_account(
            "Early", "CASH", D("1000.00"), self.accountant, opening_date=self.today - 10 * DAY
        )
        self.ok(
            41, finance_services.record_expense, D("100.00"), early.pk, "FEED",
            self.accountant, date=self.expense_date,
        )
        self.assertTrue(
            FinancialTransaction.objects.filter(account=early, date=self.expense_date).exists(),
            "step 41: it counts on its own day",
        )
        for date, code in (
            (self.today + DAY, "date_in_future"),
            (self.today - 31 * DAY, "date_too_old"),
            (self.today - 25 * DAY, "date_too_early"),
        ):
            self.refused(
                41, ValidationFailed, code, finance_services.record_expense,
                D("100.00"), early.pk, "FEED", self.accountant, date=date,
            )
        self.refused(
            41, ValidationFailed, "date_too_early", finance_services.record_customer_payment,
            self.sale.pk, D("10.00"), self.bank.pk, "BANK", self.staff,
            date=self.sale.date - DAY,
        )
        self.refused(
            41, ValidationFailed, "date_too_early", finance_services.record_refund,
            self.sale.pk, D("10.00"), self.bank.pk, "BANK", self.accountant,
            date=self.sale.date - DAY,
        )
        young = farm_services.create_batch(
            self.product.pk, "B-004", 20, self.today, self.admin
        )
        draft = sales_services.create_draft_sale(self.customer.pk, self.staff)
        sales_services.add_sale_item(
            draft.pk, self.product.pk, young.pk, 1, D("100.00"), self.staff
        )
        self.refused(
            41, ValidationFailed, "date_too_early", sales_services.confirm_sale,
            draft.pk, self.manager, self.today - DAY,
        )
        # Money that arrives later cannot be spent earlier.
        late = finance_services.create_financial_account(
            "Late", "CASH", D("0"), self.accountant, opening_date=self.today - 10 * DAY
        )
        self.ok(
            41, finance_services.record_customer_payment, self.sale.pk, D("300.00"),
            late.pk, "CASH", self.staff, date=self.today,
        )
        self.refused(
            41, Conflict, "overdraft", finance_services.record_expense,
            D("100.00"), late.pk, "FEED", self.accountant, date=self.today - DAY,
        )

        # Lock dates.
        with self.assertRaises(PermissionDenied):
            finance_services.set_lock_date(self.today - DAY, "close", self.manager)
        finance_services.set_lock_date(self.today - DAY, "close", self.admin)
        self.refused(
            41, ValidationFailed, "period_locked", finance_services.record_expense,
            D("100.00"), self.bank.pk, "FEED", self.accountant, date=self.today - DAY,
        )
        self.ok(
            41, finance_services.record_expense, D("100.00"), self.bank.pk, "FEED",
            self.accountant, date=self.today,
        )
        last = Expense.objects.latest("pk")
        voided = self.ok(41, finance_services.void_expense, last.pk, "typed twice", self.accountant)
        reversal = FinancialTransaction.objects.get(reverses=voided.financial_transaction)
        self.eq(41, reversal.date, self.today, "(a void is dated today)")

    def steps_39_and_40(self):
        out = StringIO()
        call_command("check_integrity", stdout=out)
        self.assertIn("No problems found", out.getvalue(), "step 39")
        # Step 40: every service call above that succeeded wrote an audit entry
        # (checked at each call by ok()). Voids carry the VOID action, and the
        # ledgers hold no unaudited row.
        for entity, model in (("PAYMENT", Payment), ("EXPENSE", Expense), ("TRANSFER", Transfer)):
            for row in model.objects.filter(status="VOIDED"):
                self.assertTrue(self.voided_in_audit(entity, row.pk), f"step 40: {entity}")
