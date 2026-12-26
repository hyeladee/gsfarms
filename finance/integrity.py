"""
The integrity check for the finance tables (architecture doc §2.4.4 and §2.4.8).

Read-only. Called through `finance.selectors.integrity_problems()`.
"""

from collections import defaultdict

from audit.selectors import audit_actions
from common.dates import today
from common.integrity import (
    IntegrityProblem,
    audit_gaps,
    collect,
    ids_text,
    problem_for,
)
from finance import selectors
from finance.models import (
    Expense,
    FinancialAccount,
    FinancialTransaction,
    Payment,
    PeriodLock,
    Transfer,
)

IN = FinancialTransaction.Direction.IN
OUT = FinancialTransaction.Direction.OUT


def find_problems() -> list[IntegrityProblem]:
    return [*_payments(), *_reversals(), *_dates(), *_balances(), *_audit()]


def _payments() -> list[IntegrityProblem]:
    """A payment matches its transaction, and points at exactly one target."""
    different_amount, wrong_direction, two_targets, bad_refund = [], [], [], []
    for payment in Payment.objects.select_related("financial_transaction"):
        txn = payment.financial_transaction
        if txn.amount != payment.amount:
            different_amount.append(payment.pk)
        expected = IN if payment.type == Payment.Type.PAYMENT else OUT
        if txn.direction != expected:
            wrong_direction.append(payment.pk)
        if (payment.sale_id is None) == (payment.opening_balance_id is None):
            two_targets.append(payment.pk)
        if payment.opening_balance_id is not None and payment.type != Payment.Type.PAYMENT:
            bad_refund.append(payment.pk)
    return collect(
        problem_for(
            "money.payment_amount_differs",
            "payments whose amount differs from their transaction",
            different_amount,
        ),
        problem_for(
            "money.payment_direction",
            "payments whose transaction runs the wrong way (PAYMENT is IN, REFUND is OUT)",
            wrong_direction,
        ),
        problem_for(
            "money.payment_target",
            "payments that do not point at exactly one of a sale and an opening balance",
            two_targets,
        ),
        problem_for(
            "money.opening_refund",
            "refunds on an opening balance",
            bad_refund,
        ),
    )


def _reversals() -> list[IntegrityProblem]:
    """A voided payment, refund or expense has one reversal, a transfer has two."""
    voided = Payment.Status.VOIDED
    expected: dict[int, str] = {}  # original transaction id -> what was voided
    for model, name in ((Payment, "payment"), (Expense, "expense")):
        for pk, txn_id in model.objects.filter(status=voided).values_list(
            "pk", "financial_transaction_id"
        ):
            expected[txn_id] = f"{name} {pk}"
    for pk, out_id, in_id in Transfer.objects.filter(status=voided).values_list(
        "pk", "source_transaction_id", "destination_transaction_id"
    ):
        expected[out_id] = f"transfer {pk}"
        expected[in_id] = f"transfer {pk}"

    reversals = defaultdict(list)
    for txn in FinancialTransaction.objects.filter(
        type=FinancialTransaction.Type.REVERSAL
    ):
        reversals[txn.reverses_id].append(txn)
    originals = {
        txn.pk: txn
        for txn in FinancialTransaction.objects.filter(pk__in=set(expected) | set(reversals))
    }

    missing, mismatched = [], []
    for original_id, what in expected.items():
        found = reversals.get(original_id, [])
        if len(found) != 1:
            missing.append(f"{what} (transaction {original_id})")
            continue
        reversal, original = found[0], originals[original_id]
        opposite = OUT if original.direction == IN else IN
        if (
            reversal.account_id != original.account_id
            or reversal.amount != original.amount
            or reversal.direction != opposite
        ):
            mismatched.append(reversal.pk)
    unused = [
        txn.pk
        for original_id, found in reversals.items()
        if original_id not in expected
        for txn in found
    ]
    problems = []
    if missing:
        problems.append(
            IntegrityProblem(
                "reversals.missing",
                "voided records without exactly one reversal: " + ", ".join(sorted(missing)),
            )
        )
    return problems + collect(
        problem_for(
            "reversals.mismatch",
            "reversals that differ from the transaction they reverse in account, amount or direction",
            mismatched,
        ),
        problem_for(
            "reversals.unused",
            "reversal transactions that no voided record accounts for",
            unused,
        ),
    )


def _dates() -> list[IntegrityProblem]:
    """No transaction before its account opened, and none after today."""
    day = today()
    openings = dict(FinancialAccount.objects.values_list("pk", "opening_date"))
    early, future = [], []
    for pk, account_id, date in FinancialTransaction.objects.values_list(
        "pk", "account_id", "date"
    ):
        if date < openings[account_id]:
            early.append(pk)
        if date > day:
            future.append(pk)
    return collect(
        problem_for(
            "dates.before_account_opening",
            "transactions dated before their account's opening date",
            early,
        ),
        problem_for("dates.future", "transactions dated after today", future),
    )


def _balances() -> list[IntegrityProblem]:
    """Warning only: an account below zero (a void can cause it, §2.4.7)."""
    balances = selectors.account_current_balance_many(
        FinancialAccount.objects.values_list("pk", flat=True)
    )
    return collect(
        problem_for(
            "balance.negative",
            "accounts with a balance below zero (a void can cause this)",
            [pk for pk, balance in balances.items() if balance < 0],
            warning=True,
        )
    )


def _audit() -> list[IntegrityProblem]:
    problems = audit_gaps(
        "FINANCIAL_ACCOUNT",
        list(FinancialAccount.objects.values_list("pk", flat=True)),
        [],
        audit_actions("FINANCIAL_ACCOUNT"),
    ) + audit_gaps(
        "PERIOD_LOCK",
        list(PeriodLock.objects.values_list("pk", flat=True)),
        [],
        audit_actions("PERIOD_LOCK"),
    )
    for entity, model in (("PAYMENT", Payment), ("EXPENSE", Expense), ("TRANSFER", Transfer)):
        problems += audit_gaps(
            entity,
            list(model.objects.values_list("pk", flat=True)),
            list(
                model.objects.filter(status=model.Status.VOIDED).values_list(
                    "pk", flat=True
                )
            ),
            audit_actions(entity),
        )
    return problems
