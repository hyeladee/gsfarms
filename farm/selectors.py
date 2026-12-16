"""
Reading farm data (architecture doc §1.3.2 and §5.2).

Read-only: no transaction, no audit entry, no permission check. Each derived
figure is defined here, once (§2.1, principle 3).
"""

from django.db.models import Sum
from django.db.models.functions import Coalesce

from farm.models import BirdMovement


def live_quantity(batch_id: int) -> int:
    """Birds alive in the batch: the sum of every movement (§5.2)."""
    return BirdMovement.objects.filter(batch_id=batch_id).aggregate(
        total=Coalesce(Sum("quantity"), 0)
    )["total"]


def quarantined_quantity(batch_id: int) -> int:
    """
    Birds in quarantine right now (§5.2).

    PLACEHOLDER: quarantine events do not exist until build step 9, so nothing
    can be in quarantine yet. Step 9 replaces this with the real formula and
    deletes the test that guards this line.
    """
    return 0


def available_quantity(batch_id: int) -> int:
    """Birds that can be sold or recorded: live minus quarantined (§5.2)."""
    return live_quantity(batch_id) - quarantined_quantity(batch_id)
