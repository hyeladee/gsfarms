"""Finance data (architecture doc §7.1)."""

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower

from common.models import CreatedAtModel, LedgerModel, RequestKeyModel, VoidMarkerModel
from common.validators import MONEY_DECIMAL_PLACES, MONEY_MAX_DIGITS, NAME_MAX_LENGTH


class FinancialAccount(CreatedAtModel):
    """
    A place the business keeps money: cash, a bank account or a POS terminal
    (§7.1). Not a ledger: its name, opening figures and is_active can change,
    but only through the account services, and every change is audited.
    """

    class Type(models.TextChoices):
        CASH = "CASH", "Cash"
        BANK = "BANK", "Bank"
        POS = "POS", "POS"

    name = models.CharField(max_length=NAME_MAX_LENGTH)
    # Never changes after the account is created.
    type = models.CharField(max_length=4, choices=Type.choices)
    # The balance at the start of opening_date. The service gives opening_date
    # its default (today); it is not a database default, which cannot follow
    # the business time zone.
    opening_balance = models.DecimalField(
        max_digits=MONEY_MAX_DIGITS,
        decimal_places=MONEY_DECIMAL_PLACES,
        default=0,
    )
    opening_date = models.DateField()
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("name"), name="finance_financialaccount_name_ci_unique"
            ),
            models.CheckConstraint(
                condition=~models.Q(name=""),
                name="finance_financialaccount_name_not_blank",
            ),
            models.CheckConstraint(
                condition=models.Q(opening_balance__gte=0),
                name="finance_financialaccount_opening_balance_not_negative",
            ),
        ]

    def __str__(self):
        return self.name


class PeriodLock(LedgerModel):
    """
    The lock date, kept as history. Rows are added and never touched again;
    the newest row holds the current lock date (§7.1). Rows are written only
    by set_lock_date().
    """

    # "Before today" depends on the day, so set_lock_date() checks it. A
    # database rule cannot.
    locked_until = models.DateField()
    reason = models.TextField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        permissions = [("set_lock_date", "Can set the lock date")]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(reason=""), name="finance_periodlock_reason_not_blank"
            ),
        ]

    def __str__(self):
        return f"Locked until {self.locked_until}"


class FinancialTransaction(LedgerModel):
    """
    The cash-movement ledger (§7.1): every event that changes an account's
    balance is one row here. Append-only: a mistake is cancelled by a REVERSAL
    row, never by editing this one. Rows are written only by finance services.
    """

    class Direction(models.TextChoices):
        IN = "IN", "In"
        OUT = "OUT", "Out"

    class Type(models.TextChoices):
        CUSTOMER_PAYMENT = "CUSTOMER_PAYMENT", "Customer payment"
        CUSTOMER_REFUND = "CUSTOMER_REFUND", "Customer refund"
        EXPENSE = "EXPENSE", "Expense"
        TRANSFER = "TRANSFER", "Transfer"
        REVERSAL = "REVERSAL", "Reversal"

    account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="transactions"
    )
    direction = models.CharField(max_length=3, choices=Direction.choices)
    amount = models.DecimalField(
        max_digits=MONEY_MAX_DIGITS, decimal_places=MONEY_DECIMAL_PLACES
    )
    # When the money moved: typed by the user for the money services (§2.4.2),
    # always today for a REVERSAL.
    date = models.DateField()
    type = models.CharField(max_length=16, choices=Type.choices)
    # The transaction this one cancels. Set only on a REVERSAL, and an original
    # can be reversed only once (the one-to-one field is unique).
    reverses = models.OneToOneField(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reversal",
    )
    reference = models.CharField(max_length=NAME_MAX_LENGTH, blank=True, default="")
    description = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        indexes = [models.Index(fields=["account", "date"], name="finance_tx_account_date")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name="finance_financialtransaction_amount_positive",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(type="REVERSAL", reverses__isnull=False)
                    | (~models.Q(type="REVERSAL") & models.Q(reverses__isnull=True))
                ),
                name="finance_financialtransaction_reverses_only_reversal",
            ),
            # Direction and type go together (§7.1). A REVERSAL takes the
            # opposite direction of its original, which a row rule cannot see;
            # the void services and check_integrity cover that.
            models.CheckConstraint(
                condition=(
                    models.Q(type="CUSTOMER_PAYMENT", direction="IN")
                    | models.Q(type__in=["CUSTOMER_REFUND", "EXPENSE"], direction="OUT")
                    | models.Q(type__in=["TRANSFER", "REVERSAL"])
                ),
                name="finance_financialtransaction_direction_matches_type",
            ),
        ]

    def __str__(self):
        return f"{self.direction} {self.amount} on account {self.account_id} ({self.date})"


class Payment(RequestKeyModel, VoidMarkerModel):
    """
    Money received from a customer, or paid back to one (§7.1). `type` says
    which. Written by record_customer_payment() and record_refund(); the only change ever allowed is being voided.
    """

    class Type(models.TextChoices):
        PAYMENT = "PAYMENT", "Payment"
        REFUND = "REFUND", "Refund"

    # Text references, so finance never imports sales.models (§1.2). Exactly
    # one of the two is set: a payment is on a sale or on an opening balance
    # (a database rule below). `sale` is empty for a payment on an opening
    # balance.
    sale = models.ForeignKey(
        "sales.Sale",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payments",
    )
    opening_balance = models.ForeignKey(
        "sales.CustomerOpeningBalance",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payments",
    )
    type = models.CharField(max_length=7, choices=Type.choices)
    financial_transaction = models.OneToOneField(
        FinancialTransaction, on_delete=models.PROTECT, related_name="payment"
    )
    # Always above 0, for both types. A refund is a REFUND row with a positive
    # amount, never a negative number.
    amount = models.DecimalField(
        max_digits=MONEY_MAX_DIGITS, decimal_places=MONEY_DECIMAL_PLACES
    )
    # Must equal the type of the account used.
    method = models.CharField(max_length=4, choices=FinancialAccount.Type.choices)
    notes = models.TextField(blank=True, default="")
    # Who recorded it (for a refund, who paid it out).
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta(VoidMarkerModel.Meta):
        permissions = [
            ("record_refund", "Can pay money back to a customer"),
            ("void_payment", "Can void a payment or a refund"),
        ]
        constraints = VoidMarkerModel.Meta.constraints + [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name="finance_payment_amount_positive",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(sale__isnull=False, opening_balance__isnull=True)
                    | models.Q(sale__isnull=True, opening_balance__isnull=False)
                ),
                name="finance_payment_one_target",
            ),
            # V1 has no refund on an opening balance (§9.2).
            models.CheckConstraint(
                condition=models.Q(opening_balance__isnull=True)
                | models.Q(type="PAYMENT"),
                name="finance_payment_opening_balance_only_payment",
            ),
        ]

    def __str__(self):
        if self.opening_balance_id is not None:
            return f"{self.type} {self.amount} on opening balance {self.opening_balance_id}"
        return f"{self.type} {self.amount} on sale {self.sale_id}"


class Expense(RequestKeyModel, VoidMarkerModel):
    """
    Money the business spent (§7.1). It points at its one OUT transaction, and
    the account, amount and date are read from there. Written by
    record_expense(); the only change ever allowed is being voided.
    """

    class Category(models.TextChoices):
        FEED = "FEED", "Feed"
        TRANSPORTATION = "TRANSPORTATION", "Transportation"
        HEALTH = "HEALTH", "Health"
        UTILITIES = "UTILITIES", "Utilities"
        CONSUMABLES = "CONSUMABLES", "Consumables"
        RENT = "RENT", "Rent"
        WAGES = "WAGES", "Wages"
        OTHER = "OTHER", "Other"

    financial_transaction = models.OneToOneField(
        FinancialTransaction, on_delete=models.PROTECT, related_name="expense"
    )
    category = models.CharField(max_length=14, choices=Category.choices)
    # A text reference, so finance never imports farm.models (§1.2). Any batch
    # status is allowed: late costs such as a final feed bill are real.
    batch = models.ForeignKey(
        "farm.Batch", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    notes = models.TextField(blank=True, default="")

    class Meta(VoidMarkerModel.Meta):
        permissions = [("void_expense", "Can void an expense")]

    def __str__(self):
        return f"Expense {self.pk} ({self.category})"


class Transfer(RequestKeyModel, VoidMarkerModel):
    """
    Money moved between two of the business's own accounts (§7.1): one OUT
    transaction on the source and one IN transaction on the destination, bound
    together here. Never revenue or expense. Written by execute_transfer(); the
    only change ever allowed is being voided.
    """

    source_transaction = models.OneToOneField(
        FinancialTransaction, on_delete=models.PROTECT, related_name="out_transfer"
    )
    destination_transaction = models.OneToOneField(
        FinancialTransaction, on_delete=models.PROTECT, related_name="in_transfer"
    )
    notes = models.TextField(blank=True, default="")

    class Meta(VoidMarkerModel.Meta):
        permissions = [
            ("execute_transfer", "Can move money between accounts"),
            ("void_transfer", "Can void a transfer"),
        ]
        constraints = VoidMarkerModel.Meta.constraints + [
            # The two legs are two different transactions.
            models.CheckConstraint(
                condition=~models.Q(source_transaction=models.F("destination_transaction")),
                name="finance_transfer_legs_differ",
            ),
        ]

    def __str__(self):
        return f"Transfer {self.pk}"
