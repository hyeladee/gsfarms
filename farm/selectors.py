"""
Reading farm data (architecture doc §1.3.2 and §5.2).

Read-only: no transaction, no audit entry, no permission check. Each derived
figure is defined here, once (§2.1, principle 3).
"""

from django.db.models import Case, F, IntegerField, Sum, When
from django.db.models.functions import Coalesce

from farm.models import BirdMovement, QuarantineEvent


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


def available_quantity(batch_id: int) -> int:
    """Birds that can be sold or recorded: live minus quarantined (§5.2)."""
    return live_quantity(batch_id) - quarantined_quantity(batch_id)
