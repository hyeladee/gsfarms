"""Finance services (architecture doc §7.3)."""

import datetime
from collections.abc import Iterable
from decimal import Decimal

from django.db import IntegrityError, connection, transaction

from audit.services import CREATE, UPDATE, field_changes, log_event
from common.dates import clean_opening_date, today
from common.errors import Conflict, NotFound, ValidationFailed
from common.transactions import require_transaction
from common.validators import (
    NAME_MAX_LENGTH,
    clean_choice,
    clean_money,
    clean_reason,
    clean_text,
)
from finance.models import FinancialAccount, PeriodLock
from finance.selectors import (
    account_current_balance,
    account_has_transactions,
    lock_date,
)
from finance.shapes import AccountChanges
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


# ---------------------------------------------------------------- accounts


def acquire_account_lock(account_ids: Iterable[int]) -> dict[int, FinancialAccount]:
    """
    Lock the given account rows, in ascending id, until the caller's
    transaction ends (§7.3). Internal: no permission check.

    One fixed order stops two requests each holding an account the other needs
    (§2.1, principle 7). Take it before reading any balance you will act on.
    Returns the locked accounts by id, read after the lock, so the caller sees
    current values. An id that does not exist is NotFound.
    """
    require_transaction()
    ids = sorted(set(account_ids))
    locked = {
        account.pk: account
        for account in FinancialAccount.objects.select_for_update()
        .filter(pk__in=ids)
        .order_by("pk")
    }
    for account_id in ids:
        if account_id not in locked:
            raise NotFound("FinancialAccount", account_id)
    return locked


def create_financial_account(
    name: str,
    type: str,
    opening_balance: Decimal | int,
    user,
    opening_date: datetime.date | None = None,
) -> FinancialAccount:
    """
    Create an active account (§7.3). It needs no request_key: its unique name
    already refuses a duplicate (§2.4.6).
    """
    authorize(user, "finance.add_financialaccount")
    fields = {
        "name": _clean_name(name),
        "type": clean_choice(type, FinancialAccount.Type.values, "type"),
        "opening_balance": clean_money(opening_balance, "opening_balance", allow_zero=True),
        "opening_date": clean_opening_date(opening_date),
    }
    with transaction.atomic():
        _require_name_free(fields["name"])
        try:
            # A nested block, so the duplicate check below can still query.
            with transaction.atomic():
                account = FinancialAccount.objects.create(**fields)
        except IntegrityError:
            # Another request saved the same name a moment ago.
            _require_name_free(fields["name"])
            raise
        log_event(
            user,
            CREATE,
            account,
            {
                "name": fields["name"],
                "type": fields["type"],
                "opening_balance": f"{fields['opening_balance']:.2f}",
                "opening_date": fields["opening_date"].isoformat(),
                "is_active": True,
            },
        )
    return account


def update_financial_account(
    account_id: int, changes: AccountChanges, user
) -> FinancialAccount:
    """
    Change name, is_active, opening_balance or opening_date (§7.3). A key left
    out is not changed, and `type` is never accepted.

    opening_balance and opening_date change only while the account has no
    transactions. An account that ends inactive must have a balance of 0, so
    one call that sets both is_active=False and opening_balance=0 is fine.
    Renaming an inactive account is not blocked by money left in it by a void.
    """
    authorize(user, "finance.change_financialaccount")
    cleaned = _clean_changes(changes)
    with transaction.atomic():
        account = acquire_account_lock([account_id])[account_id]
        before = {name: getattr(account, name) for name in cleaned}
        changed = {
            name: value for name, value in cleaned.items() if before[name] != value
        }
        if not changed:
            raise ValidationFailed("nothing_to_change", "Nothing was changed.")
        if _OPENING_FIELDS & changed.keys() and account_has_transactions(account.pk):
            raise Conflict(
                "account_has_transactions",
                "The opening balance and date cannot change once the account "
                "has transactions.",
            )
        if "name" in changed:
            _require_name_free(changed["name"], exclude_pk=account.pk)
        if not changed.get("is_active", account.is_active) and (
            changed.keys() & {"is_active", "opening_balance"}
        ):
            # With no transactions the balance is the new opening balance.
            balance = changed.get("opening_balance")
            if balance is None:
                balance = account_current_balance(account.pk)
            _require_zero_balance(balance)
        for name, value in changed.items():
            setattr(account, name, value)
        try:
            with transaction.atomic():
                account.save(update_fields=list(changed))
        except IntegrityError:
            if "name" in changed:
                _require_name_free(changed["name"], exclude_pk=account.pk)
            raise
        log_event(user, UPDATE, account, field_changes(before, changed))
    return account


def deactivate_financial_account(account_id: int, user) -> FinancialAccount:
    """
    Stop an account being used for new payments, refunds, expenses and
    transfers (§7.3). Only when its balance is 0, so no money is left in an
    account nobody can use. Voids on it still work.
    """
    authorize(user, "finance.change_financialaccount")
    with transaction.atomic():
        account = acquire_account_lock([account_id])[account_id]
        if not account.is_active:
            raise Conflict("already_inactive", "This account is already inactive.")
        _require_zero_balance(account_current_balance(account.pk))
        before = {"is_active": account.is_active}
        account.is_active = False
        account.save(update_fields=["is_active"])
        log_event(user, UPDATE, account, field_changes(before, {"is_active": False}))
    return account


def _clean_name(value: str) -> str:
    return clean_text(value, "name", max_length=NAME_MAX_LENGTH, required=True)


def _clean_is_active(value: bool) -> bool:
    if not isinstance(value, bool):
        raise ValidationFailed("invalid_type", "Choose yes or no.", "is_active")
    return value


def _clean_opening_balance(value: Decimal | int) -> Decimal:
    return clean_money(value, "opening_balance", allow_zero=True)


def _clean_opening_date(value: datetime.date) -> datetime.date:
    return clean_opening_date(value)


_CLEANERS = {
    "name": _clean_name,
    "is_active": _clean_is_active,
    "opening_balance": _clean_opening_balance,
    "opening_date": _clean_opening_date,
}
_OPENING_FIELDS = frozenset({"opening_balance", "opening_date"})


def _clean_changes(changes: AccountChanges) -> dict[str, object]:
    cleaned = {}
    for name, value in changes.items():
        if name not in _CLEANERS:
            raise ValidationFailed("unknown_field", "This cannot be changed.", name)
        # No key may be sent as None: an account has nothing that can be cleared.
        if value is None:
            raise ValidationFailed("required", "This field is required.", name)
        cleaned[name] = _CLEANERS[name](value)
    return cleaned


def _require_name_free(name: str, exclude_pk: int | None = None) -> None:
    """Refuse a name another account has, and say whose it is."""
    other = (
        FinancialAccount.objects.exclude(pk=exclude_pk).filter(name__iexact=name).first()
    )
    if other is not None:
        raise Conflict(
            "account_name_taken",
            f"That name belongs to the account {other.name} (account {other.pk}).",
        )


def _require_zero_balance(balance: Decimal) -> None:
    if balance != 0:
        raise Conflict(
            "account_balance_not_zero",
            "An inactive account must have a balance of 0. Move the money out first.",
        )
