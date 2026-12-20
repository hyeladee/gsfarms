"""
Reading finance data (architecture doc §7.1, §7.2).

Read-only: no transaction, no audit entry, no permission check.
"""

from datetime import date
from decimal import Decimal

from common.errors import NotFound
from finance.models import FinancialAccount, PeriodLock


def lock_date() -> date | None:
    """The current lock date: the newest row's date, or None if never set."""
    return (
        PeriodLock.objects.order_by("-id")
        .values_list("locked_until", flat=True)
        .first()
    )


def account_has_transactions(account_id: int) -> bool:
    """
    True once any FinancialTransaction exists on the account, a voided one or
    a reversal included (§7.3: opening figures can change only before that).

    PLACEHOLDER until step 14, when FinancialTransaction exists: no account can
    have a transaction yet. A guard test in finance/test_accounts.py fails the
    moment that model exists, so this cannot be forgotten.
    """
    return False


def account_current_balance(account_id: int) -> Decimal:
    """
    opening_balance + money in - money out, over every transaction of the
    account (§7.2). The one definition of an account balance.

    PLACEHOLDER until step 14: with no transactions the balance is the opening
    balance. The same guard test covers it.
    """
    balance = (
        FinancialAccount.objects.filter(pk=account_id)
        .values_list("opening_balance", flat=True)
        .first()
    )
    if balance is None:
        raise NotFound("FinancialAccount", account_id)
    return balance
