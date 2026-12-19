"""Finance data (architecture doc §7.1)."""

from django.conf import settings
from django.db import models

from common.models import LedgerModel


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
