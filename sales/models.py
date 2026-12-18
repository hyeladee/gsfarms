"""
Sales (architecture doc §6.1).

Rows are written only by sales.services. A sale changes only while it is a
DRAFT (through the draft services), apart from its confirmation and
cancellation.
"""

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower

from common.models import CreatedAtModel, RequestKeyModel
from common.validators import CODE_MAX_LENGTH, REASON_MAX_LENGTH


class Sale(RequestKeyModel, CreatedAtModel):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        CONFIRMED = "CONFIRMED", "Confirmed"
        CANCELLED = "CANCELLED", "Cancelled"

    class Channel(models.TextChoices):
        DIRECT = "DIRECT", "Direct"
        PHONE = "PHONE", "Phone"
        WHATSAPP = "WHATSAPP", "WhatsApp"
        ONLINE = "ONLINE", "Online"

    # Made by create_draft_sale from the sale's own id (for example S-000042).
    # It is empty for a moment inside that one transaction, because the id is
    # only known once the row is saved. Many NULLs are allowed in a unique
    # column, so the unique rule below still holds.
    sale_number = models.CharField(
        max_length=CODE_MAX_LENGTH, null=True, blank=True, editable=False
    )
    # A text reference, so sales never imports crm.models (§1.2).
    customer = models.ForeignKey(
        "crm.Customer", on_delete=models.PROTECT, related_name="sales"
    )
    # Empty while DRAFT. Given when the sale is confirmed.
    date = models.DateField(null=True, blank=True)
    channel = models.CharField(max_length=8, choices=Channel.choices)
    status = models.CharField(
        max_length=9, choices=Status.choices, default=Status.DRAFT
    )
    discount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    cancel_reason = models.TextField(null=True, blank=True, max_length=REASON_MAX_LENGTH)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("sale_number"), name="sales_sale_number_ci_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(discount__gte=0), name="sales_sale_discount_not_negative"
            ),
            models.CheckConstraint(
                condition=~models.Q(status="CONFIRMED")
                | models.Q(date__isnull=False, confirmed_at__isnull=False),
                name="sales_sale_confirmed_has_date",
            ),
        ]

    def __str__(self):
        return self.sale_number or f"Sale {self.pk}"
