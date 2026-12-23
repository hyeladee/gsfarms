"""Finance services (architecture doc §7.3)."""

import datetime
from collections.abc import Iterable
from decimal import Decimal

from django.db import IntegrityError, connection, transaction

from audit.services import CREATE, UPDATE, VOID, field_changes, log_event
from common.dates import clean_money_date, clean_opening_date, today
from common.errors import Conflict, NotFound, ValidationFailed
from common.request_keys import clean_request_key, run_once
from common.transactions import require_transaction
from common.validators import (
    NAME_MAX_LENGTH,
    NOTES_MAX_LENGTH,
    clean_choice,
    clean_money,
    clean_reason,
    clean_text,
)
from finance.models import (
    Expense,
    FinancialAccount,
    FinancialTransaction,
    Payment,
    PeriodLock,
    Transfer,
)
from finance.selectors import (
    account_current_balance,
    account_has_transactions,
    account_lowest_balance_since,
    lock_date,
    sale_amount_paid,
    sale_amount_refunded,
    sale_lowest_net_paid_since,
)
from farm.selectors import get_batch
from finance.shapes import AccountChanges
from sales.selectors import opening_balance_outstanding, outstanding_balance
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


def record_customer_payment(
    sale_id: int,
    amount: Decimal,
    account_id: int,
    method: str,
    user,
    date: datetime.date | None = None,
    request_key=None,
) -> Payment:
    """
    Take a payment on a CONFIRMED sale (§7.3). One transaction: a transaction
    row (IN, CUSTOMER_PAYMENT), the Payment that points at it, and the audit
    entry.

    Lock order (§2.1, principle 7): the period lock, then the Sale row, then
    the account row. Sending the same request_key again returns the payment
    that already exists and writes nothing (§2.4.6).
    """
    authorize(user, "finance.add_payment")
    sale_id = _clean_id(sale_id, "sale_id")
    account_id = _clean_id(account_id, "account_id")
    amount = clean_money(amount, "amount")
    method = clean_choice(method, FinancialAccount.Type.values, "method")
    key = clean_request_key(request_key)

    def work() -> Payment:
        # The sales door back into finance is a function-level import: sales
        # already imports finance.services, so a module-level import here
        # would be a circle.
        from sales.services import acquire_sale_lock

        locked_until = acquire_period_lock()
        sale = acquire_sale_lock(sale_id)
        if sale.status != "CONFIRMED":
            raise Conflict(
                "sale_not_confirmed", "Payments are only taken on a confirmed sale."
            )
        account = acquire_account_lock([account_id])[account_id]
        if not account.is_active:
            raise Conflict("account_not_active", "That account is not active.")
        if account.type != method:
            raise ValidationFailed(
                "method_mismatch",
                "The payment method must be the type of the account.",
                "method",
            )
        day = clean_money_date(
            date,
            "date",
            locked_until=locked_until,
            not_before=max(account.opening_date, sale.date),
        )
        owed = outstanding_balance(sale.id)
        if amount > owed:
            raise Conflict(
                "overpayment",
                f"The customer owes {owed:.2f} on this sale. "
                "A payment cannot be more than that.",
            )
        money = FinancialTransaction.objects.create(
            account=account,
            direction=FinancialTransaction.Direction.IN,
            amount=amount,
            date=day,
            type=FinancialTransaction.Type.CUSTOMER_PAYMENT,
            reference=f"Sale {sale.id}",
            created_by=user,
        )
        payment = Payment.objects.create(
            sale_id=sale.id,
            type=Payment.Type.PAYMENT,
            financial_transaction=money,
            amount=amount,
            method=method,
            received_by=user,
            request_key=key,
        )
        log_event(
            user,
            CREATE,
            payment,
            {
                "sale_id": sale.id,
                "type": Payment.Type.PAYMENT,
                "amount": f"{amount:.2f}",
                "account_id": account.pk,
                "method": method,
                "date": day.isoformat(),
                "transaction_id": money.pk,
            },
        )
        return payment

    return run_once(Payment, key, work)


def record_opening_balance_payment(
    opening_balance_id: int,
    amount: Decimal,
    account_id: int,
    method: str,
    user,
    date: datetime.date | None = None,
    request_key=None,
) -> Payment:
    """
    Take a payment toward a customer's opening balance (§7.3). One transaction:
    a transaction row (IN, CUSTOMER_PAYMENT), the Payment that points at it
    (type PAYMENT, opening_balance set, sale empty), and the audit entry. It
    touches no stock and no revenue figure.

    Lock order (§2.1, principle 7): the period lock, then the opening balance
    row, then the account row. Sending the same request_key again returns the
    payment that already exists and writes nothing (§2.4.6).
    """
    authorize(user, "finance.add_payment")
    balance_id = _clean_id(opening_balance_id, "opening_balance_id")
    account_id = _clean_id(account_id, "account_id")
    amount = clean_money(amount, "amount")
    method = clean_choice(method, FinancialAccount.Type.values, "method")
    key = clean_request_key(request_key)

    def work() -> Payment:
        from sales.services import acquire_opening_balance_lock

        locked_until = acquire_period_lock()
        balance = acquire_opening_balance_lock(balance_id)
        if balance.status != "POSTED":
            raise Conflict(
                "opening_balance_not_posted",
                "Payments are only taken on an opening balance that has not "
                "been voided.",
            )
        account = acquire_account_lock([account_id])[account_id]
        if not account.is_active:
            raise Conflict("account_not_active", "That account is not active.")
        if account.type != method:
            raise ValidationFailed(
                "method_mismatch",
                "The payment method must be the type of the account.",
                "method",
            )
        day = clean_money_date(
            date,
            "date",
            locked_until=locked_until,
            not_before=max(account.opening_date, balance.date),
        )
        owed = opening_balance_outstanding(balance.id)
        if amount > owed:
            raise Conflict(
                "overpayment",
                f"The customer owes {owed:.2f} on this opening balance. "
                "A payment cannot be more than that.",
            )
        money = FinancialTransaction.objects.create(
            account=account,
            direction=FinancialTransaction.Direction.IN,
            amount=amount,
            date=day,
            type=FinancialTransaction.Type.CUSTOMER_PAYMENT,
            reference=f"Opening balance {balance.id}",
            created_by=user,
        )
        payment = Payment.objects.create(
            opening_balance_id=balance.id,
            type=Payment.Type.PAYMENT,
            financial_transaction=money,
            amount=amount,
            method=method,
            received_by=user,
            request_key=key,
        )
        log_event(
            user,
            CREATE,
            payment,
            {
                "opening_balance_id": balance.id,
                "type": Payment.Type.PAYMENT,
                "amount": f"{amount:.2f}",
                "account_id": account.pk,
                "method": method,
                "date": day.isoformat(),
                "transaction_id": money.pk,
            },
        )
        return payment

    return run_once(Payment, key, work)


def record_refund(
    sale_id: int,
    amount: Decimal,
    account_id: int,
    method: str,
    user,
    date: datetime.date | None = None,
    notes: str | None = None,
    request_key=None,
) -> Payment:
    """
    Pay money back to a customer on a CONFIRMED sale (§7.3). One transaction:
    a transaction row (OUT, CUSTOMER_REFUND), the Payment (REFUND) that points
    at it, and the audit entry. It touches no stock and no return.

    Lock order (§2.1, principle 7): the period lock, then the Sale row, then
    the account row. The amount cannot be more than net_paid at the end of any
    day from `date` to today, and the account may not go below zero on any of
    those days (§2.4.7). Sending the same request_key again returns the refund
    that already exists and writes nothing (§2.4.6).
    """
    authorize(user, "finance.record_refund")
    sale_id = _clean_id(sale_id, "sale_id")
    account_id = _clean_id(account_id, "account_id")
    amount = clean_money(amount, "amount")
    method = clean_choice(method, FinancialAccount.Type.values, "method")
    text = clean_text(notes, "notes", max_length=NOTES_MAX_LENGTH)
    key = clean_request_key(request_key)

    def work() -> Payment:
        from sales.services import acquire_sale_lock

        locked_until = acquire_period_lock()
        sale = acquire_sale_lock(sale_id)
        if sale.status != "CONFIRMED":
            raise Conflict(
                "sale_not_confirmed", "Refunds are only paid on a confirmed sale."
            )
        account = acquire_account_lock([account_id])[account_id]
        if not account.is_active:
            raise Conflict("account_not_active", "That account is not active.")
        if account.type != method:
            raise ValidationFailed(
                "method_mismatch",
                "The refund method must be the type of the account.",
                "method",
            )
        day = clean_money_date(
            date,
            "date",
            locked_until=locked_until,
            not_before=max(account.opening_date, sale.date),
        )
        net_paid = sale_amount_paid(sale.id) - sale_amount_refunded(sale.id)
        if amount > net_paid:
            raise Conflict(
                "refund_exceeds_paid",
                f"The customer has paid {net_paid:.2f} and not been refunded. "
                "A refund cannot be more than that.",
            )
        if amount > sale_lowest_net_paid_since(sale.id, day):
            raise Conflict(
                "refund_exceeds_paid",
                "On that date the customer had paid less than this refund, "
                "so it cannot be dated then.",
            )
        if amount > account_lowest_balance_since(account.pk, day):
            raise Conflict(
                "overdraft",
                "The account does not have enough money for this refund.",
            )
        money = FinancialTransaction.objects.create(
            account=account,
            direction=FinancialTransaction.Direction.OUT,
            amount=amount,
            date=day,
            type=FinancialTransaction.Type.CUSTOMER_REFUND,
            reference=f"Sale {sale.id}",
            created_by=user,
        )
        refund = Payment.objects.create(
            sale_id=sale.id,
            type=Payment.Type.REFUND,
            financial_transaction=money,
            amount=amount,
            method=method,
            notes=text,
            received_by=user,
            request_key=key,
        )
        log_event(
            user,
            CREATE,
            refund,
            {
                "sale_id": sale.id,
                "type": Payment.Type.REFUND,
                "amount": f"{amount:.2f}",
                "account_id": account.pk,
                "method": method,
                "date": day.isoformat(),
                "transaction_id": money.pk,
            },
        )
        return refund

    return run_once(Payment, key, work)


def void_payment(payment_id: int, reason: str, user) -> Payment:
    """
    Void a payment or a refund recorded by mistake (§7.3). The row stays, marked
    VOIDED, and a REVERSAL transaction (same account and amount, opposite
    direction, dated today) cancels its money. Never blocked by a balance
    (§2.4.7). Needs no request_key: a second void is already refused.

    Lock order: the Sale row first (the opening balance row, for a payment on
    one). No account lock is needed, because every payment and refund on the
    sale locks the same row first.
    """
    authorize(user, "finance.void_payment")
    payment_id = _clean_id(payment_id, "payment_id")
    why = clean_reason(reason, "reason")
    with transaction.atomic():
        found = Payment.objects.filter(pk=payment_id).first()
        if found is None:
            raise NotFound("Payment", payment_id)
        # The Sale lock (or the opening balance lock) first, then read the
        # payment again: it may have been voided while we waited.
        from sales.services import acquire_opening_balance_lock, acquire_sale_lock

        if found.opening_balance_id is not None:
            balance = acquire_opening_balance_lock(found.opening_balance_id)
            sale = None
        else:
            sale = acquire_sale_lock(found.sale_id)
            balance = None
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        if payment.status != Payment.Status.POSTED:
            raise Conflict("already_voided", "This record is already voided.")
        if balance is not None:
            if balance.status != "POSTED":
                raise Conflict(
                    "opening_balance_not_posted",
                    "Only payments on an opening balance that has not been "
                    "voided can be voided.",
                )
        else:
            if sale.status != "CONFIRMED":
                raise Conflict(
                    "sale_not_confirmed",
                    "Only payments on a confirmed sale can be voided.",
                )
            if payment.type == Payment.Type.PAYMENT:
                net_paid = sale_amount_paid(sale.id) - sale_amount_refunded(sale.id)
                if payment.amount > net_paid:
                    raise Conflict(
                        "void_exceeds_net_paid",
                        "The customer has been refunded. Void the refund first.",
                    )
        original = payment.financial_transaction
        opposite = (
            FinancialTransaction.Direction.OUT
            if original.direction == FinancialTransaction.Direction.IN
            else FinancialTransaction.Direction.IN
        )
        reversal = FinancialTransaction.objects.create(
            account_id=original.account_id,
            direction=opposite,
            amount=original.amount,
            date=today(),
            type=FinancialTransaction.Type.REVERSAL,
            reverses=original,
            reference=f"Void of {payment.type.lower()} {payment.pk}",
            created_by=user,
        )
        payment.mark_voided(user=user, reason=why)
        log_event(
            user,
            VOID,
            payment,
            {
                "status": {"from": "POSTED", "to": "VOIDED"},
                "void_reason": why,
                "reversal_transaction_id": reversal.pk,
            },
        )
    return payment


def record_expense(
    amount: Decimal,
    account_id: int,
    category: str,
    user,
    date: datetime.date | None = None,
    batch_id: int | None = None,
    notes: str | None = None,
    request_key=None,
) -> Expense:
    """
    Record money the business spent (§7.3). One transaction: a transaction row
    (OUT, EXPENSE), the Expense that points at it, and the audit entry.

    Lock order (§2.1, principle 7): the period lock, then the account row. The
    account may not go below zero on any day from `date` to today (§2.4.7).
    Sending the same request_key again returns the expense that already exists
    and writes nothing (§2.4.6).
    """
    authorize(user, "finance.add_expense")
    account_id = _clean_id(account_id, "account_id")
    amount = clean_money(amount, "amount")
    chosen = clean_choice(category, Expense.Category.values, "category")
    batch = None if batch_id is None else _clean_id(batch_id, "batch_id")
    text = clean_text(notes, "notes", max_length=NOTES_MAX_LENGTH)
    key = clean_request_key(request_key)

    def work() -> Expense:
        locked_until = acquire_period_lock()
        account = acquire_account_lock([account_id])[account_id]
        if not account.is_active:
            raise Conflict("account_not_active", "That account is not active.")
        if batch is not None and get_batch(batch) is None:
            raise NotFound("Batch", batch)
        day = clean_money_date(
            date, "date", locked_until=locked_until, not_before=account.opening_date
        )
        if amount > account_lowest_balance_since(account.pk, day):
            raise Conflict(
                "overdraft",
                "The account does not have enough money for this expense.",
            )
        money = FinancialTransaction.objects.create(
            account=account,
            direction=FinancialTransaction.Direction.OUT,
            amount=amount,
            date=day,
            type=FinancialTransaction.Type.EXPENSE,
            reference=f"Expense: {chosen}",
            description=text,
            created_by=user,
        )
        expense = Expense.objects.create(
            financial_transaction=money,
            category=chosen,
            batch_id=batch,
            notes=text,
            request_key=key,
        )
        log_event(
            user,
            CREATE,
            expense,
            {
                "amount": f"{amount:.2f}",
                "account_id": account.pk,
                "category": chosen,
                "batch_id": batch,
                "date": day.isoformat(),
                "notes": text,
                "transaction_id": money.pk,
            },
        )
        return expense

    return run_once(Expense, key, work)


def void_expense(expense_id: int, reason: str, user) -> Expense:
    """
    Void an expense recorded by mistake (§7.3). The row stays, marked VOIDED,
    and a REVERSAL transaction (same account and amount, IN, dated today)
    gives the money back. Never blocked by a balance (§2.4.7). Needs no
    request_key: a second void is already refused.

    Locks the Expense row. No period lock and no account lock: a void takes no
    typed date and is never blocked by a balance.
    """
    authorize(user, "finance.void_expense")
    expense_id = _clean_id(expense_id, "expense_id")
    why = clean_reason(reason, "reason")
    with transaction.atomic():
        expense = (
            Expense.objects.select_for_update()
            .select_related("financial_transaction")
            .filter(pk=expense_id)
            .first()
        )
        if expense is None:
            raise NotFound("Expense", expense_id)
        if expense.status != Expense.Status.POSTED:
            raise Conflict("already_voided", "This record is already voided.")
        original = expense.financial_transaction
        reversal = FinancialTransaction.objects.create(
            account_id=original.account_id,
            direction=FinancialTransaction.Direction.IN,
            amount=original.amount,
            date=today(),
            type=FinancialTransaction.Type.REVERSAL,
            reverses=original,
            reference=f"Void of expense {expense.pk}",
            created_by=user,
        )
        expense.mark_voided(user=user, reason=why)
        log_event(
            user,
            VOID,
            expense,
            {
                "status": {"from": "POSTED", "to": "VOIDED"},
                "void_reason": why,
                "reversal_transaction_id": reversal.pk,
            },
        )
    return expense


def execute_transfer(
    source_account_id: int,
    dest_account_id: int,
    amount: Decimal,
    user,
    date: datetime.date | None = None,
    notes: str | None = None,
    request_key=None,
) -> Transfer:
    """
    Move money between two of the business's own accounts (§7.3). One
    transaction: an OUT transaction on the source, an IN transaction on the
    destination, the Transfer that binds them, and the audit entry. It is never
    revenue or expense.

    Lock order (§2.1, principle 7): the period lock, then both account rows in
    ascending id. The source may not go below zero on any day from `date` to
    today (§2.4.7). Sending the same request_key again returns the transfer
    that already exists and writes nothing (§2.4.6).
    """
    authorize(user, "finance.execute_transfer")
    source_id = _clean_id(source_account_id, "source_account_id")
    dest_id = _clean_id(dest_account_id, "dest_account_id")
    amount = clean_money(amount, "amount")
    text = clean_text(notes, "notes", max_length=NOTES_MAX_LENGTH)
    key = clean_request_key(request_key)
    if source_id == dest_id:
        raise ValidationFailed(
            "same_account",
            "The money must go to a different account.",
            "dest_account_id",
        )

    def work() -> Transfer:
        locked_until = acquire_period_lock()
        accounts = acquire_account_lock([source_id, dest_id])
        source, dest = accounts[source_id], accounts[dest_id]
        for account in (source, dest):
            if not account.is_active:
                raise Conflict(
                    "account_not_active", f"The account {account.name} is not active."
                )
        day = clean_money_date(
            date,
            "date",
            locked_until=locked_until,
            not_before=max(source.opening_date, dest.opening_date),
        )
        if amount > account_lowest_balance_since(source.pk, day):
            raise Conflict(
                "overdraft",
                "The source account does not have enough money for this transfer.",
            )
        leg_out = FinancialTransaction.objects.create(
            account=source,
            direction=FinancialTransaction.Direction.OUT,
            amount=amount,
            date=day,
            type=FinancialTransaction.Type.TRANSFER,
            reference=f"Transfer to account {dest.pk}",
            description=text,
            created_by=user,
        )
        leg_in = FinancialTransaction.objects.create(
            account=dest,
            direction=FinancialTransaction.Direction.IN,
            amount=amount,
            date=day,
            type=FinancialTransaction.Type.TRANSFER,
            reference=f"Transfer from account {source.pk}",
            description=text,
            created_by=user,
        )
        transfer = Transfer.objects.create(
            source_transaction=leg_out,
            destination_transaction=leg_in,
            notes=text,
            request_key=key,
        )
        log_event(
            user,
            CREATE,
            transfer,
            {
                "amount": f"{amount:.2f}",
                "source_account_id": source.pk,
                "dest_account_id": dest.pk,
                "date": day.isoformat(),
                "notes": text,
                "source_transaction_id": leg_out.pk,
                "destination_transaction_id": leg_in.pk,
            },
        )
        return transfer

    return run_once(Transfer, key, work)


def void_transfer(transfer_id: int, reason: str, user) -> Transfer:
    """
    Void a transfer recorded by mistake (§7.3). The row stays, marked VOIDED,
    and two REVERSAL transactions dated today put the money back: an IN on the
    source and an OUT on the destination. Both are created or neither. Never
    blocked by a balance (§2.4.7). Needs no request_key: a second void is
    already refused.

    Locks the Transfer row. No period lock and no account lock: a void takes no
    typed date and is never blocked by a balance.
    """
    authorize(user, "finance.void_transfer")
    transfer_id = _clean_id(transfer_id, "transfer_id")
    why = clean_reason(reason, "reason")
    with transaction.atomic():
        transfer = (
            Transfer.objects.select_for_update()
            .select_related("source_transaction", "destination_transaction")
            .filter(pk=transfer_id)
            .first()
        )
        if transfer is None:
            raise NotFound("Transfer", transfer_id)
        if transfer.status != Transfer.Status.POSTED:
            raise Conflict("already_voided", "This record is already voided.")
        out_leg = transfer.source_transaction
        in_leg = transfer.destination_transaction
        back_to_source = FinancialTransaction.objects.create(
            account_id=out_leg.account_id,
            direction=FinancialTransaction.Direction.IN,
            amount=out_leg.amount,
            date=today(),
            type=FinancialTransaction.Type.REVERSAL,
            reverses=out_leg,
            reference=f"Void of transfer {transfer.pk}",
            created_by=user,
        )
        out_of_destination = FinancialTransaction.objects.create(
            account_id=in_leg.account_id,
            direction=FinancialTransaction.Direction.OUT,
            amount=in_leg.amount,
            date=today(),
            type=FinancialTransaction.Type.REVERSAL,
            reverses=in_leg,
            reference=f"Void of transfer {transfer.pk}",
            created_by=user,
        )
        transfer.mark_voided(user=user, reason=why)
        log_event(
            user,
            VOID,
            transfer,
            {
                "status": {"from": "POSTED", "to": "VOIDED"},
                "void_reason": why,
                "reversal_transaction_ids": [back_to_source.pk, out_of_destination.pk],
            },
        )
    return transfer


def _clean_id(value: int, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationFailed("invalid_type", "Enter a valid id.", field)
    return value
