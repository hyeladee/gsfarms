"""
Reading finance data (architecture doc §7.1).

Read-only: no transaction, no audit entry, no permission check.
"""

from datetime import date

from finance.models import PeriodLock


def lock_date() -> date | None:
    """The current lock date: the newest row's date, or None if never set."""
    return (
        PeriodLock.objects.order_by("-id")
        .values_list("locked_until", flat=True)
        .first()
    )
