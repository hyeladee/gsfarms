"""
The audit log (architecture doc §8.1). Append-only.

Rows are written only by audit.services.log_event().
"""

from django.conf import settings
from django.db import models

from common.models import LedgerModel


class AuditLog(LedgerModel):
    class Action(models.TextChoices):
        CREATE = "CREATE", "Create"
        UPDATE = "UPDATE", "Update"
        DELETE = "DELETE", "Delete"  # only for removing a draft sale item
        CONFIRM = "CONFIRM", "Confirm"
        CANCEL = "CANCEL", "Cancel"
        VOID = "VOID", "Void"
        LOGIN = "LOGIN", "Login"
        LOGOUT = "LOGOUT", "Logout"

    class EntityType(models.TextChoices):
        USER = "USER", "User"
        CUSTOMER = "CUSTOMER", "Customer"
        PRODUCT = "PRODUCT", "Product"
        BATCH = "BATCH", "Batch"
        BIRD_MOVEMENT = "BIRD_MOVEMENT", "Bird movement"
        QUARANTINE_EVENT = "QUARANTINE_EVENT", "Quarantine event"
        MORTALITY = "MORTALITY", "Mortality"
        SALE = "SALE", "Sale"
        SALE_ITEM = "SALE_ITEM", "Sale item"
        SALE_RETURN = "SALE_RETURN", "Sale return"
        SALE_ADJUSTMENT = "SALE_ADJUSTMENT", "Sale adjustment"
        OPENING_BALANCE = "OPENING_BALANCE", "Opening balance"
        FINANCIAL_ACCOUNT = "FINANCIAL_ACCOUNT", "Financial account"
        PAYMENT = "PAYMENT", "Payment"
        EXPENSE = "EXPENSE", "Expense"
        TRANSFER = "TRANSFER", "Transfer"
        PERIOD_LOCK = "PERIOD_LOCK", "Period lock"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    action = models.CharField(max_length=10, choices=Action.choices)
    entity_type = models.CharField(max_length=20, choices=EntityType.choices)
    entity_id = models.PositiveIntegerField()
    changed_values = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]
        indexes = [
            # "Show me the history of this record."
            models.Index(fields=["entity_type", "entity_id"], name="audit_entity_idx"),
        ]

    def __str__(self):
        return f"{self.action} {self.entity_type} {self.entity_id}"
