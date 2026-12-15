"""
Customers (architecture doc §4.1).

Rows are written only by crm.services.
"""

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower

from common.models import CreatedAtModel
from common.validators import EMAIL_MAX_LENGTH, NAME_MAX_LENGTH, PHONE_MAX_LENGTH


class Customer(CreatedAtModel):
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    # No phone or email is stored as NULL, never "". Many rows may be NULL in a
    # unique column, but only one could hold the empty string.
    phone = models.CharField(
        max_length=PHONE_MAX_LENGTH, null=True, blank=True, unique=True
    )
    email = models.EmailField(max_length=EMAIL_MAX_LENGTH, null=True, blank=True)
    address = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    # Unused in V1: for a future storefront account.
    user_account = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="customer",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower("email"), name="crm_customer_email_ci_unique"),
            models.CheckConstraint(
                condition=~models.Q(name=""), name="crm_customer_name_not_blank"
            ),
            models.CheckConstraint(
                condition=~models.Q(phone=""), name="crm_customer_phone_not_blank"
            ),
            models.CheckConstraint(
                condition=~models.Q(email=""), name="crm_customer_email_not_blank"
            ),
        ]

    def __str__(self):
        return self.name
