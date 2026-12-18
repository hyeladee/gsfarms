"""
Reading sales data (architecture doc §1.3.2 and §6.2).

Read-only: no transaction, no audit entry, no permission check. Each derived
figure is defined here, once (§2.1, principle 3).
"""

from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, Sum
from django.db.models.functions import Coalesce

from sales.models import SaleItem

_MONEY = DecimalField(max_digits=20, decimal_places=2)


def subtotal(sale_id: int) -> Decimal:
    """The sum of quantity x unit_price over the sale's items (§6.2)."""
    line = ExpressionWrapper(F("quantity") * F("unit_price"), output_field=_MONEY)
    return SaleItem.objects.filter(sale_id=sale_id).aggregate(
        total=Coalesce(Sum(line), Decimal("0.00"), output_field=_MONEY)
    )["total"]


def quantity_on_sale(sale_id: int, batch_id: int) -> int:
    """Birds of one batch that the sale's items ask for, added together."""
    return SaleItem.objects.filter(sale_id=sale_id, batch_id=batch_id).aggregate(
        total=Coalesce(Sum("quantity"), 0)
    )["total"]
