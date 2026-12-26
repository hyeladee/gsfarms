"""
Reading farm data (architecture doc §1.3.2 and §5.2).

Read-only: no transaction, no audit entry, no permission check. Each derived
figure is defined here, once (§2.1, principle 3).
"""

from collections.abc import Iterable
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Case, Count, F, IntegerField, Q, Sum, When
from django.db.models.functions import Coalesce

from common.errors import NotFound
from common.integrity import IntegrityProblem
from farm.models import Batch, BirdMovement, MortalityRecord, Product, QuarantineEvent
from farm.shapes import BatchFigures, BatchInfo, ProductInfo, QuarantineTotals

# Birds in quarantine: every START counts up, every other event counts down.
_QUARANTINE_SIGN = Case(
    When(type=QuarantineEvent.Type.START, then=F("quantity")),
    default=-F("quantity"),
    output_field=IntegerField(),
)
_RATE_STEP = Decimal("0.0001")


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
    return QuarantineEvent.objects.filter(batch_id=batch_id).aggregate(
        total=Coalesce(Sum(_QUARANTINE_SIGN), 0)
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


def quarantine_totals(batch_id: int) -> QuarantineTotals:
    """
    The reporting totals of a batch's quarantine events (§5.2):
    total_quarantined = START - VOID, total_released = RELEASE,
    total_died_in_quarantine = DIED. All zero if the batch has no events.
    """
    Type = QuarantineEvent.Type
    sums = QuarantineEvent.objects.filter(batch_id=batch_id).aggregate(
        start=Coalesce(Sum("quantity", filter=Q(type=Type.START)), 0),
        void=Coalesce(Sum("quantity", filter=Q(type=Type.VOID)), 0),
        released=Coalesce(Sum("quantity", filter=Q(type=Type.RELEASE)), 0),
        died=Coalesce(Sum("quantity", filter=Q(type=Type.DIED)), 0),
    )
    return QuarantineTotals(
        total_quarantined=sums["start"] - sums["void"],
        total_released=sums["released"],
        total_died_in_quarantine=sums["died"],
    )


def mortality_rate(batch_id: int) -> Decimal:
    """
    Birds that died, as a fraction of the birds placed (§5.2): the POSTED
    mortality records over initial_quantity, to 4 decimal places. Reporting
    only, never used to validate anything. A voided record is ignored.
    """
    initial = (
        Batch.objects.filter(pk=batch_id)
        .values_list("initial_quantity", flat=True)
        .first()
    )
    if initial is None:
        raise NotFound("Batch", batch_id)
    died = MortalityRecord.objects.filter(
        batch_id=batch_id, status=MortalityRecord.Status.POSTED
    ).aggregate(total=Coalesce(Sum("quantity"), 0))["total"]
    return _rate(died, initial)


def _rate(died: int, initial: int) -> Decimal:
    return (Decimal(died) / Decimal(initial)).quantize(
        _RATE_STEP, rounding=ROUND_HALF_UP
    )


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


# --- Bulk versions (§1.3.2) ---------------------------------------------------
# Each one answers for a whole page of records in a fixed number of queries,
# however many ids are asked for. The single-record functions above stay the
# definition, and a test checks that these give exactly the same answers.


def _sum_by(queryset, key: str, expression) -> dict[int, int]:
    """{key value: SUM(expression)} in one grouped query."""
    return dict(
        queryset.values(key).order_by().annotate(total=Sum(expression)).values_list(key, "total")
    )


def batch_figures(batch_ids: Iterable[int]) -> dict[int, BatchFigures]:
    """
    live, quarantined, available quantity and mortality rate for every batch
    asked for, in four queries. An id that is not a batch is left out.
    """
    initial = dict(
        Batch.objects.filter(pk__in=set(batch_ids)).values_list("pk", "initial_quantity")
    )
    live = _sum_by(BirdMovement.objects.filter(batch_id__in=initial), "batch_id", "quantity")
    quarantined = _sum_by(
        QuarantineEvent.objects.filter(batch_id__in=initial), "batch_id", _QUARANTINE_SIGN
    )
    died = _sum_by(
        MortalityRecord.objects.filter(
            batch_id__in=initial, status=MortalityRecord.Status.POSTED
        ),
        "batch_id",
        "quantity",
    )
    figures = {}
    for batch_id, placed in initial.items():
        live_now = live.get(batch_id, 0)
        held = quarantined.get(batch_id, 0)
        figures[batch_id] = BatchFigures(
            batch_id=batch_id,
            live_quantity=live_now,
            quarantined_quantity=held,
            available_quantity=live_now - held,
            mortality_rate=_rate(died.get(batch_id, 0), placed),
        )
    return figures


def quarantine_totals_many(batch_ids: Iterable[int]) -> dict[int, QuarantineTotals]:
    """
    The quarantine totals of every batch asked for, in two queries. A batch
    with no events gets all zeros; an id that is not a batch is left out.
    """
    ids = set(
        Batch.objects.filter(pk__in=set(batch_ids)).values_list("pk", flat=True)
    )
    Type = QuarantineEvent.Type
    rows = (
        QuarantineEvent.objects.filter(batch_id__in=ids)
        .values("batch_id")
        .order_by()
        .annotate(
            start=Coalesce(Sum("quantity", filter=Q(type=Type.START)), 0),
            void=Coalesce(Sum("quantity", filter=Q(type=Type.VOID)), 0),
            released=Coalesce(Sum("quantity", filter=Q(type=Type.RELEASE)), 0),
            died=Coalesce(Sum("quantity", filter=Q(type=Type.DIED)), 0),
        )
    )
    found = {
        row["batch_id"]: QuarantineTotals(
            total_quarantined=row["start"] - row["void"],
            total_released=row["released"],
            total_died_in_quarantine=row["died"],
        )
        for row in rows
    }
    return {pk: found.get(pk, QuarantineTotals(0, 0, 0)) for pk in ids}


def quarantine_remaining_many(start_event_ids: Iterable[int]) -> dict[int, int]:
    """
    Birds still in quarantine for every incident asked for, in two queries.
    An id that is not a START event is left out (the single version gives 0).
    """
    starts = dict(
        QuarantineEvent.objects.filter(
            pk__in=set(start_event_ids), type=QuarantineEvent.Type.START
        ).values_list("pk", "quantity")
    )
    left = _sum_by(QuarantineEvent.objects.filter(origin_id__in=starts), "origin_id", "quantity")
    return {pk: quantity - left.get(pk, 0) for pk, quantity in starts.items()}


def movement_counts(movement_type: str) -> dict[int, int]:
    """
    {reference_id: number of movements of that type} in one query, for the
    integrity check of `sales` (a confirmed sale has one SALE movement per item).
    """
    rows = (
        BirdMovement.objects.filter(type=movement_type, reference_id__isnull=False)
        .values("reference_id")
        .order_by()
        .annotate(n=Count("pk"))
    )
    return {row["reference_id"]: row["n"] for row in rows}


def integrity_problems() -> list[IntegrityProblem]:
    """
    Every fact of §2.4.4 about the farm tables that the data breaks (§2.4.8).
    Read-only. The checks live in farm/integrity.py, which uses this module, so
    it is imported only when asked for.
    """
    from farm.integrity import find_problems

    return find_problems()
