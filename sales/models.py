"""
Sales (architecture doc §6.1).

Rows are written only by sales.services. A sale changes only while it is a
DRAFT (through the draft services), apart from its confirmation and
cancellation.
"""

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower

from common.models import CreatedAtModel, LedgerModel, RequestKeyModel, VoidMarkerModel
from common.validators import (
    CODE_MAX_LENGTH,
    MAX_QTY,
    NOTES_MAX_LENGTH,
    REASON_MAX_LENGTH,
)


class Sale(RequestKeyModel, CreatedAtModel):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        CONFIRMED = "CONFIRMED", "Confirmed"
        CANCELLED = "CANCELLED", "Cancelled"

    # V1 has two channels. More (PHONE, WHATSAPP) can be added later with one
    # line and a migration; a confirmed sale is never edited, so a sale entered
    # as DIRECT stays DIRECT.
    class Channel(models.TextChoices):
        DIRECT = "DIRECT", "Direct"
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
        permissions = [
            ("confirm_sale", "Can confirm a sale"),
            ("cancel_sale", "Can cancel a sale"),
        ]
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


class SaleItem(CreatedAtModel):
    """
    One line of a sale. Rows are added, changed and removed only while the sale
    is a DRAFT, by sales.services. The line's value (quantity x unit_price) is
    never stored: sales.selectors defines it.
    """

    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, related_name="items")
    # Text references, so sales never imports farm.models (§1.2). No reverse
    # accessor on the farm models either.
    product = models.ForeignKey("farm.Product", on_delete=models.PROTECT, related_name="+")
    # Must belong to `product`. The service checks it; the database does not.
    batch = models.ForeignKey("farm.Batch", on_delete=models.PROTECT, related_name="+")
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1, quantity__lte=MAX_QTY),
                name="sales_saleitem_quantity_range",
            ),
            models.CheckConstraint(
                condition=models.Q(unit_price__gte=0),
                name="sales_saleitem_unit_price_not_negative",
            ),
        ]

    def __str__(self):
        return f"{self.quantity} x {self.unit_price} (sale {self.sale_id})"


class SaleReturn(VoidMarkerModel, RequestKeyModel):
    """
    One event of birds coming back from a customer (§6.1). Written by
    sales.services.record_return. The only change ever made is void_return
    marking it VOIDED, and a voided return counts for nothing.
    """

    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, related_name="returns")
    date = models.DateField()
    reason = models.TextField(max_length=REASON_MAX_LENGTH)
    notes = models.TextField(null=True, blank=True, max_length=NOTES_MAX_LENGTH)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta(VoidMarkerModel.Meta):
        permissions = [
            ("record_return", "Can record a return"),
            ("void_return", "Can void a return"),
        ]

    def __str__(self):
        return f"Return {self.pk} (sale {self.sale_id})"


class SaleReturnItem(LedgerModel):
    """
    One line of a return. The birds go back to the batch of the sale item.
    Never changed: the void marker on the SaleReturn covers its lines.
    """

    sale_return = models.ForeignKey(
        SaleReturn, on_delete=models.PROTECT, related_name="items"
    )
    # Must belong to the return's sale. The service checks it.
    sale_item = models.ForeignKey(
        SaleItem, on_delete=models.PROTECT, related_name="return_items"
    )
    quantity = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1, quantity__lte=MAX_QTY),
                name="sales_salereturnitem_quantity_range",
            ),
            models.UniqueConstraint(
                fields=["sale_return", "sale_item"],
                name="sales_salereturnitem_item_once",
            ),
        ]

    def __str__(self):
        return f"{self.quantity} of sale item {self.sale_item_id}"


class SaleAdjustment(VoidMarkerModel, RequestKeyModel):
    """
    Lowers what a customer owes on a sale, with no money moving and no birds
    (§6.1). Written by sales.services.record_sale_adjustment. The only change
    ever made is void_sale_adjustment marking it VOIDED.
    """

    class Reason(models.TextChoices):
        RETURNED_BIRDS = "RETURNED_BIRDS", "Returned birds"
        DAMAGE_WAIVED = "DAMAGE_WAIVED", "Damage waived"
        DISCOUNT = "DISCOUNT", "Discount"
        OTHER = "OTHER", "Other"

    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, related_name="adjustments")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    reason = models.CharField(max_length=14, choices=Reason.choices)
    # The return this is for. Must be a POSTED return of the same sale; the
    # service checks that.
    sale_return = models.ForeignKey(
        SaleReturn,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="adjustments",
    )
    notes = models.TextField(max_length=NOTES_MAX_LENGTH)
    # Set by the system (today), never typed in.
    date = models.DateField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta(VoidMarkerModel.Meta):
        permissions = [
            ("record_adjustment", "Can record a sale adjustment"),
            ("void_adjustment", "Can void a sale adjustment"),
        ]
        constraints = VoidMarkerModel.Meta.constraints + [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name="sales_saleadjustment_amount_positive",
            ),
            models.CheckConstraint(
                condition=~models.Q(reason="RETURNED_BIRDS")
                | models.Q(sale_return__isnull=False),
                name="sales_saleadjustment_returned_birds_has_return",
            ),
        ]

    def __str__(self):
        return f"Adjustment {self.pk} of {self.amount} (sale {self.sale_id})"


class CustomerOpeningBalance(VoidMarkerModel, RequestKeyModel):
    """
    What a customer already owed on the day of the move from Excel (§6.1): one
    amount, with no birds and no sale, and never revenue. Written by
    sales.services.record_opening_balance. The only change ever made is
    void_opening_balance marking it VOIDED.
    """

    customer = models.ForeignKey(
        "crm.Customer", on_delete=models.PROTECT, related_name="opening_balances"
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    # Set by the system (today), never typed in.
    date = models.DateField()
    notes = models.TextField(max_length=NOTES_MAX_LENGTH)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta(VoidMarkerModel.Meta):
        permissions = [
            ("record_opening_balance", "Can record a customer opening balance"),
            ("void_opening_balance", "Can void a customer opening balance"),
        ]
        constraints = VoidMarkerModel.Meta.constraints + [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name="sales_customeropeningbalance_amount_positive",
            ),
            # One live opening balance per customer, so it cannot grow into a
            # second way of selling on credit. A voided one does not count.
            models.UniqueConstraint(
                fields=["customer"],
                condition=models.Q(status="POSTED"),
                name="sales_customeropeningbalance_one_posted",
            ),
        ]

    def __str__(self):
        return f"Opening balance {self.pk} of {self.amount} (customer {self.customer_id})"
