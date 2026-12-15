"""Writing to the audit log (architecture doc §2.2 and §8.2)."""

import json
from typing import Any

from django.db import models

from audit.changes import field_changes  # noqa: F401  (offered to other apps)
from audit.models import AuditLog
from common.transactions import require_transaction

Entity = AuditLog.EntityType

# What other apps may import from audit: log_event, field_changes and these
# action names. They import them from here and from nowhere else in audit.
CREATE = AuditLog.Action.CREATE
UPDATE = AuditLog.Action.UPDATE
DELETE = AuditLog.Action.DELETE
CONFIRM = AuditLog.Action.CONFIRM
CANCEL = AuditLog.Action.CANCEL
VOID = AuditLog.Action.VOID
LOGIN = AuditLog.Action.LOGIN
LOGOUT = AuditLog.Action.LOGOUT

# Which entity type each model is logged as. Written as "app.Model" text, so
# audit does not import the other apps.
ENTITY_TYPES: dict[str, str] = {
    "users.User": Entity.USER,
    "crm.Customer": Entity.CUSTOMER,
    "farm.Product": Entity.PRODUCT,
    "farm.Batch": Entity.BATCH,
    "farm.BirdMovement": Entity.BIRD_MOVEMENT,
    "farm.QuarantineEvent": Entity.QUARANTINE_EVENT,
    "farm.MortalityRecord": Entity.MORTALITY,
    "sales.Sale": Entity.SALE,
    "sales.SaleItem": Entity.SALE_ITEM,
    "sales.SaleReturn": Entity.SALE_RETURN,
    "sales.SaleAdjustment": Entity.SALE_ADJUSTMENT,
    "sales.CustomerOpeningBalance": Entity.OPENING_BALANCE,
    "finance.FinancialAccount": Entity.FINANCIAL_ACCOUNT,
    "finance.Payment": Entity.PAYMENT,
    "finance.Expense": Entity.EXPENSE,
    "finance.Transfer": Entity.TRANSFER,
    "finance.PeriodLock": Entity.PERIOD_LOCK,
}


def log_event(
    user: Any,
    action: str,
    entity: models.Model,
    delta: dict[str, Any] | None = None,
) -> AuditLog:
    """
    Record one change. Internal: called only by other services, never by views.

    It opens no transaction of its own. It joins the caller's, so the change
    and its audit row are saved together or not at all. A failed check below is
    a programming error, and rolls the caller's change back.

    delta must already be plain JSON: money as text, dates as ISO text (see
    audit.changes).
    """
    require_transaction()
    if not (
        user is not None
        and user.pk is not None
        and user.is_authenticated
        and user.is_active
    ):
        raise ValueError("The audit log needs an active, signed-in user.")
    if action not in AuditLog.Action.values:
        raise ValueError(f"Unknown audit action: {action!r}")
    label = entity._meta.label
    if label not in ENTITY_TYPES:
        raise ValueError(f"{label} is not an audited model.")
    if entity.pk is None:
        raise ValueError("Save the record before logging it.")
    if delta is not None:
        if not isinstance(delta, dict):
            raise TypeError("delta must be a dictionary.")
        # Raises TypeError or ValueError for Decimal, date, NaN and the like.
        json.dumps(delta, allow_nan=False)
    return AuditLog.objects.create(
        user=user,
        action=action,
        entity_type=ENTITY_TYPES[label],
        entity_id=entity.pk,
        changed_values=delta,
    )
