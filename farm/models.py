"""
The farm app's records (architecture doc §5.1).

Rows are written only by farm.services.
"""

from django.db import models
from django.db.models.functions import Lower

from common.models import CreatedAtModel
from common.validators import CODE_MAX_LENGTH, NAME_MAX_LENGTH


class Product(CreatedAtModel):
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    # No sku is stored as NULL, never "". Many rows may be NULL in a unique
    # column, but only one could hold the empty string.
    sku = models.CharField(max_length=CODE_MAX_LENGTH, null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower("sku"), name="farm_product_sku_ci_unique"),
            models.CheckConstraint(
                condition=~models.Q(name=""), name="farm_product_name_not_blank"
            ),
            models.CheckConstraint(
                condition=~models.Q(sku=""), name="farm_product_sku_not_blank"
            ),
        ]

    def __str__(self):
        return self.name
