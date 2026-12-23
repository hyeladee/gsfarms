"""
Reading farm data (architecture doc §1.3.2 and §5.2).

Read-only: no transaction, no audit entry, no permission check. Each derived
figure is defined here, once (§2.1, principle 3).
"""

from django.db.models import Case, F, IntegerField, Sum, When
from django.db.models.functions import Coalesce

from farm.models import Batch, BirdMovement, Product, QuarantineEvent
from farm.shapes import BatchInfo, ProductInfo


def live_quantity(batch_id: int) -> int:
    """Birds alive in the batch: the sum of every movement (§5.2)."""
    return BirdMovement.objects.filter(batch_id=batch_id).aggregate(
        total=Coalesce(Sum("quantity"), 0)
    )["total"]


def quarantined_quantity(batch_id: int) -> int:
    """
    Birds in quarantine right now (§5.2): every START, minus every RELEASE,
    DIED and VOID.
    """
    sign = Case(
        When(type=QuarantineEvent.Type.START, then=F("quantity")),
        default=-F("quantity"),
        output_field=IntegerField(),
    )
    return QuarantineEvent.objects.filter(batch_id=batch_id).aggregate(
        total=Coalesce(Sum(sign), 0)
    )["total"]


def quarantine_remaining(start_event_id: int) -> int:
    """
    Birds still in quarantine from one incident (§5.2): the START quantity
    minus every RELEASE, DIED and VOID that points at it. 0 if there is no
    such START.
    """
    start = QuarantineEvent.objects.filter(
        pk=start_event_id, type=QuarantineEvent.Type.START
    ).first()
    if start is None:
        return 0
    left = QuarantineEvent.objects.filter(origin_id=start.pk).aggregate(
        total=Coalesce(Sum("quantity"), 0)
    )["total"]
    return start.quantity - left


def return_quarantine_start(sale_return_item_id: int) -> int | None:
    """
    The id of the quarantine START made for one returned line, or None. Only a
    return sets reference_id on a START (§5.1).
    """
    return (
        QuarantineEvent.objects.filter(
            type=QuarantineEvent.Type.START, reference_id=sale_return_item_id
        )
        .values_list("pk", flat=True)
        .first()
    )


def available_quantity(batch_id: int) -> int:
    """Birds that can be sold or recorded: live minus quarantined (§5.2)."""
    return live_quantity(batch_id) - quarantined_quantity(batch_id)


def get_product(product_id: int) -> ProductInfo | None:
    """The product's facts for other apps, or None if there is no such product."""
    product = Product.objects.filter(pk=product_id).first()
    if product is None:
        return None
    return ProductInfo(id=product.pk, name=product.name, is_active=product.is_active)


def get_batch(batch_id: int) -> BatchInfo | None:
    """The batch's facts for other apps, or None if there is no such batch."""
    batch = Batch.objects.filter(pk=batch_id).first()
    if batch is None:
        return None
    return BatchInfo(
        id=batch.pk,
        product_id=batch.product_id,
        status=batch.status,
        start_date=batch.start_date,
    )
