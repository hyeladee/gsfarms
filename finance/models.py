"""Finance data (architecture doc §7.1)."""

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower

from common.models import CreatedAtModel, LedgerModel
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
