"""Finance services (architecture doc §7.3)."""

import datetime

from django.db import connection, transaction

from audit.services import CREATE, log_event
from common.dates import today
from common.errors import ValidationFailed
from common.transactions import require_transaction
from common.validators import clean_reason
from finance.models import PeriodLock
from finance.selectors import lock_date
from users.services import authorize

# One fixed number names the period lock. PostgreSQL advisory locks are
# identified by a number, not by a table row. Nothing else may use this number.
_PERIOD_LOCK_KEY = 7_204_001


def acquire_period_lock() -> datetime.date | None:
    """
    Take the period lock in shared mode until the caller's transaction ends,
    and return the lock date (§7.3). Internal: no permission check.

    Every service that takes a typed money date calls this first, before any
    row lock (§2.1, principle 7). Any number of them can hold it together, but
    set_lock_date() needs it alone. So a dated entry is either saved before the
    lock moves, or checked against the new lock date. The date is read after
    the lock is held, and that is the only safe order.
    """
    require_transaction()
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock_shared(%s)", [_PERIOD_LOCK_KEY])
    return lock_date()


def _acquire_period_lock_exclusively() -> None:
    """Wait until no dated entry is being saved, and keep the others out."""
    require_transaction()
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_PERIOD_LOCK_KEY])


def set_lock_date(
    locked_until: datetime.date, reason: str, user
) -> PeriodLock:
    """
    Set or move the lock date (§7.3). Nothing money-related can be dated on or
    before it. Moving it back reopens a period. Every change is a new row.
    """
    authorize(user, "finance.set_lock_date")
    # datetime is a subclass of date, and must not slip through.
    if isinstance(locked_until, datetime.datetime) or not isinstance(
        locked_until, datetime.date
    ):
        raise ValidationFailed("invalid_type", "Enter a date.", "locked_until")
    text = clean_reason(reason)
    with transaction.atomic():
        _acquire_period_lock_exclusively()
        if locked_until >= today():
            raise ValidationFailed(
                "lock_date_not_past",
                "The lock date must be before today.",
                "locked_until",
            )
        previous = lock_date()
        if locked_until == previous:
            raise ValidationFailed(
                "lock_date_unchanged",
                "That is already the lock date.",
                "locked_until",
            )
        lock = PeriodLock.objects.create(
            locked_until=locked_until, reason=text, created_by=user
        )
        log_event(
            user,
            CREATE,
            lock,
            {
                "locked_until": locked_until.isoformat(),
                "previous": previous.isoformat() if previous else None,
                "reason": text,
            },
        )
    return lock
