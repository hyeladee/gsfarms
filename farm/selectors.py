"""
Reading farm data (architecture doc §1.3.2 and §5.2).

Read-only: no transaction, no audit entry, no permission check. Each derived
figure is defined here, once (§2.1, principle 3).
"""

import dataclasses
import datetime
from collections.abc import Iterable
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Case, Count, F, IntegerField, OuterRef, Q, Subquery, Sum, When
from django.db.models.functions import Coalesce, Lower

from common.dates import today
from common.errors import NotFound
from common.integrity import IntegrityProblem
from common.pagination import DEFAULT_PAGE_SIZE, Page, make_page
from farm.models import Batch, BirdMovement, MortalityRecord, Product, QuarantineEvent
from farm.shapes import (
    BatchDetail,
    BatchFigures,
    BatchInfo,
    BatchRow,
    MortalityRow,
    MovementRow,
    ProductChoice,
    ProductDetail,
    ProductInfo,
    ProductRow,
    QuarantineIncident,
    QuarantineTotals,
)

# Birds in quarantine: a START and a DIED_REVERSAL (a voided death, its birds
# come back) count up, every other event counts down. The one definition.
_QUARANTINE_SIGN = Case(
    When(type__in=[QuarantineEvent.Type.START, QuarantineEvent.Type.DIED_REVERSAL], then=F("quantity")),
    default=-F("quantity"),
    output_field=IntegerField(),
)
_RATE_STEP = Decimal("0.0001")
_PLACEMENT_TYPES = [
    BirdMovement.Type.PLACEMENT,
    BirdMovement.Type.PLACEMENT_REVERSAL,
]


def live_quantity(batch_id: int) -> int:
    """Birds alive in the batch: the sum of every movement (§5.2)."""
    return BirdMovement.objects.filter(batch_id=batch_id).aggregate(
        total=Coalesce(Sum("quantity"), 0)
    )["total"]


def quarantined_quantity(batch_id: int) -> int:
    """
    Birds in quarantine right now (§5.2): every START and DIED_REVERSAL, minus
    every RELEASE, DIED and VOID.
    """
    return QuarantineEvent.objects.filter(batch_id=batch_id).aggregate(
        total=Coalesce(Sum(_QUARANTINE_SIGN), 0)
    )["total"]


def quarantine_remaining(start_event_id: int) -> int:
    """
    Birds still in quarantine from one incident (§5.2): the START quantity
    minus every RELEASE, DIED and VOID that points at it, plus every
    DIED_REVERSAL. 0 if there is no such START.
    """
    start = QuarantineEvent.objects.filter(
        pk=start_event_id, type=QuarantineEvent.Type.START
    ).first()
    if start is None:
        return 0
    change = QuarantineEvent.objects.filter(origin_id=start.pk).aggregate(
        total=Coalesce(Sum(_QUARANTINE_SIGN), 0)
    )["total"]
    return start.quantity + change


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
    total_died_in_quarantine = DIED - DIED_REVERSAL. All zero if the batch has no events.
    """
    Type = QuarantineEvent.Type
    sums = QuarantineEvent.objects.filter(batch_id=batch_id).aggregate(
        start=Coalesce(Sum("quantity", filter=Q(type=Type.START)), 0),
        void=Coalesce(Sum("quantity", filter=Q(type=Type.VOID)), 0),
        released=Coalesce(Sum("quantity", filter=Q(type=Type.RELEASE)), 0),
        died=Coalesce(Sum("quantity", filter=Q(type=Type.DIED)), 0),
        died_back=Coalesce(Sum("quantity", filter=Q(type=Type.DIED_REVERSAL)), 0),
    )
    return QuarantineTotals(
        total_quarantined=sums["start"] - sums["void"],
        total_released=sums["released"],
        total_died_in_quarantine=sums["died"] - sums["died_back"],
    )


def mortality_rate(batch_id: int) -> Decimal:
    """
    Birds that died, as a fraction of the birds placed (§5.2): the POSTED
    mortality records over birds_placed, to 4 decimal places (0.0000 when no
    birds were placed). Reporting only, never used to validate anything. A
    voided record is ignored.
    """
    if not Batch.objects.filter(pk=batch_id).exists():
        raise NotFound("Batch", batch_id)
    initial = birds_placed(batch_id)
    died = MortalityRecord.objects.filter(
        batch_id=batch_id, status=MortalityRecord.Status.POSTED
    ).aggregate(total=Coalesce(Sum("quantity"), 0))["total"]
    return _rate(died, initial)


def birds_placed(batch_id: int) -> int:
    """Birds put into the batch: PLACEMENT minus PLACEMENT_REVERSAL (§5.2)."""
    return BirdMovement.objects.filter(
        batch_id=batch_id, type__in=_PLACEMENT_TYPES
    ).aggregate(total=Coalesce(Sum("quantity"), 0))["total"]


def earliest_batch_activity(batch_id: int) -> datetime.date | None:
    """
    The date of the earliest event still standing on the batch (§5.2), or None
    if there is none. A voided event and the entry that voids it are both
    ignored. Used to refuse a start date later than the batch's own activity.
    """
    Type = BirdMovement.Type
    pairs = {
        Type.PLACEMENT: Type.PLACEMENT_REVERSAL,
        Type.SALE: Type.SALE_REVERSAL,
        Type.RETURN: Type.RETURN_REVERSAL,
        Type.MORTALITY: Type.MORTALITY_REVERSAL,
    }
    rows = list(
        BirdMovement.objects.filter(batch_id=batch_id).values_list(
            "pk", "type", "reference_id", "date"
        )
    )
    reversed_ = {
        (kind, reference) for _, kind, reference, _ in rows if kind in pairs.values()
    }
    dates = []
    for pk, kind, reference, day in rows:
        if kind == Type.ADJUSTMENT:
            dates.append(day)
        elif kind in pairs:
            # A placement is reversed by its movement id; the others by the
            # id of the sale item, return or death that they share.
            key = pk if kind == Type.PLACEMENT else reference
            if (pairs[kind], key) not in reversed_:
                dates.append(day)
    voided = set(
        QuarantineEvent.objects.filter(
            batch_id=batch_id, type=QuarantineEvent.Type.VOID
        ).values_list("origin_id", flat=True)
    )
    dates.extend(
        QuarantineEvent.objects.filter(
            batch_id=batch_id, type=QuarantineEvent.Type.START
        )
        .exclude(pk__in=voided)
        .values_list("date", flat=True)
    )
    return min(dates) if dates else None


def _rate(died: int, initial: int) -> Decimal:
    if initial <= 0:
        return Decimal(0).quantize(_RATE_STEP)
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


# --- Lists and details for the screens (§1.3.2, step 26c) ----------------------
# Lists are paged (50 by default, 200 at most) in a stable order. A date or id
# that is missing is NotFound.


def product_list(
    search: str = "",
    active: bool | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> Page[ProductRow]:
    """
    One page of products by name. `search` matches part of the name or sku,
    ignoring capitals. `active` is True, False, or None for both.
    """
    products = Product.objects.all()
    term = (search or "").strip()
    if term:
        products = products.filter(Q(name__icontains=term) | Q(sku__icontains=term))
    if active is not None:
        products = products.filter(is_active=active)
    return make_page(
        products.order_by(Lower("name"), "pk"),
        page,
        page_size,
        lambda p: ProductRow(id=p.pk, name=p.name, sku=p.sku, is_active=p.is_active),
    )


def product_detail(product_id: int) -> ProductDetail:
    product = Product.objects.filter(pk=product_id).first()
    if product is None:
        raise NotFound("Product", product_id)
    return ProductDetail(
        id=product.pk,
        name=product.name,
        sku=product.sku,
        is_active=product.is_active,
        created_at=product.created_at,
    )


def product_choices() -> list[ProductChoice]:
    """Every active product, by name, for a picker. A farm has a handful."""
    products = Product.objects.filter(is_active=True).order_by(Lower("name"), "pk")
    return [ProductChoice(id=p.pk, name=p.name) for p in products]


def batch_list(
    search: str = "",
    status: str = "",
    product_id: int | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> Page[BatchRow]:
    """
    One page of batches, newest start date first. `search` matches part of the
    code or the product name. `status` is one of the four statuses, or blank
    for all. `product_id` narrows to one product.
    """
    batches = Batch.objects.select_related("product")
    term = (search or "").strip()
    if term:
        batches = batches.filter(Q(code__icontains=term) | Q(product__name__icontains=term))
    if status:
        batches = batches.filter(status=status)
    if product_id is not None:
        batches = batches.filter(product_id=product_id)
    return make_page(
        batches.order_by("-start_date", "-pk"),
        page,
        page_size,
        lambda b: BatchRow(
            id=b.pk,
            code=b.code,
            product_id=b.product_id,
            product_name=b.product.name,
            start_date=b.start_date,
            expected_quantity=b.expected_quantity,
            status=b.status,
        ),
    )


def batch_detail(batch_id: int) -> BatchDetail:
    batch = Batch.objects.select_related("product").filter(pk=batch_id).first()
    if batch is None:
        raise NotFound("Batch", batch_id)
    return BatchDetail(
        id=batch.pk,
        code=batch.code,
        product_id=batch.product_id,
        product_name=batch.product.name,
        start_date=batch.start_date,
        expected_quantity=batch.expected_quantity,
        status=batch.status,
        notes=batch.notes,
        created_at=batch.created_at,
        starts_later=batch.start_date > today(),
    )


def _name_of(user) -> str:
    return user.get_full_name() or user.username


def batch_movements(
    batch_id: int, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE
) -> Page[MovementRow]:
    """The bird-movement ledger of a batch, newest first."""
    movements = (
        BirdMovement.objects.filter(batch_id=batch_id)
        .select_related("created_by")
        .order_by("-date", "-pk")
    )
    page_of = make_page(
        movements,
        page,
        page_size,
        lambda m: MovementRow(
            id=m.pk,
            date=m.date,
            type=m.type,
            type_label=m.get_type_display(),
            quantity=m.quantity,
            notes=m.notes,
            created_by=_name_of(m.created_by),
        ),
    )
    # One more query marks the placements on this page that were voided.
    placed = [r.id for r in page_of.items if r.type == BirdMovement.Type.PLACEMENT]
    reversed_ids = set(
        BirdMovement.objects.filter(
            type=BirdMovement.Type.PLACEMENT_REVERSAL, reference_id__in=placed
        ).values_list("reference_id", flat=True)
    )
    return dataclasses.replace(
        page_of,
        items=tuple(
            dataclasses.replace(r, is_reversed=True) if r.id in reversed_ids else r
            for r in page_of.items
        ),
    )


def movement_batch_id(movement_id: int) -> int:
    """The batch a bird movement belongs to. NotFound if there is no such movement."""
    batch_id = (
        BirdMovement.objects.filter(pk=movement_id).values_list("batch_id", flat=True).first()
    )
    if batch_id is None:
        raise NotFound("Bird movement", movement_id)
    return batch_id


def _incidents(starts: list[QuarantineEvent]) -> list[QuarantineIncident]:
    """Turn START events into incidents, in four queries however many there are."""
    ids = [e.pk for e in starts]
    remaining = quarantine_remaining_many(ids)  # the one formula for "still in quarantine"
    outcomes: dict[int, dict[str, int]] = {pk: {} for pk in ids}
    for origin_id, kind, total in (
        QuarantineEvent.objects.filter(origin_id__in=ids)
        .values("origin_id", "type")
        .order_by()
        .annotate(total=Sum("quantity"))
        .values_list("origin_id", "type", "total")
    ):
        outcomes[origin_id][kind] = total
    return [
        QuarantineIncident(
            id=e.pk,
            batch_id=e.batch_id,
            date=e.date,
            quantity=e.quantity,
            reason=e.reason,
            remaining=remaining[e.pk],
            released=outcomes[e.pk].get("RELEASE", 0),
            died=outcomes[e.pk].get("DIED", 0) - outcomes[e.pk].get("DIED_REVERSAL", 0),
            voided=outcomes[e.pk].get("VOID", 0),
            from_return=e.reference_id is not None,
        )
        for e in starts
    ]


def quarantine_incidents(
    batch_id: int,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> Page[QuarantineIncident]:
    """
    The quarantine incidents of a batch, newest first, each with where its
    birds went.
    """
    starts = QuarantineEvent.objects.filter(
        batch_id=batch_id, type=QuarantineEvent.Type.START
    ).order_by("-date", "-pk")
    cut = make_page(starts, page, page_size, lambda e: e)
    return Page(
        items=tuple(_incidents(list(cut.items))),
        total=cut.total,
        page=cut.page,
        page_size=cut.page_size,
    )


def get_quarantine_incident(event_id: int) -> QuarantineIncident:
    """One incident by the id of its START event. NotFound if it is not a START."""
    start = QuarantineEvent.objects.filter(pk=event_id, type=QuarantineEvent.Type.START).first()
    if start is None:
        raise NotFound("Quarantine incident", event_id)
    return _incidents([start])[0]


def open_quarantine_incidents(batch_id: int) -> list[QuarantineIncident]:
    """
    Every incident of the batch that still holds birds, oldest first, for a
    picker. A batch has a handful of open incidents at a time.
    """
    starts = list(
        QuarantineEvent.objects.filter(
            batch_id=batch_id, type=QuarantineEvent.Type.START
        ).order_by("date", "pk")
    )
    return [i for i in _incidents(starts) if i.remaining > 0]


def batch_mortality(
    batch_id: int, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE
) -> Page[MortalityRow]:
    """The mortality records of a batch, newest first, voided ones included."""
    records = (
        MortalityRecord.objects.filter(batch_id=batch_id)
        .select_related("created_by")
        .order_by("-date", "-pk")
    )
    from_quarantine = set(
        QuarantineEvent.objects.filter(
            batch_id=batch_id, type=QuarantineEvent.Type.DIED
        ).values_list("reference_id", flat=True)
    )
    return make_page(
        records,
        page,
        page_size,
        _mortality_row(from_quarantine),
    )


def _mortality_row(from_quarantine: set[int]):
    def build(r) -> MortalityRow:
        return MortalityRow(
            id=r.pk,
            batch_id=r.batch_id,
            date=r.date,
            quantity=r.quantity,
            cause=r.cause or "",
            cause_category=r.cause_category,
            cause_category_label=r.get_cause_category_display(),
            is_voided=r.status == MortalityRecord.Status.VOIDED,
            void_reason=r.void_reason or "",
            from_quarantine=r.pk in from_quarantine,
            created_by=_name_of(r.created_by),
        )

    return build


def get_mortality(mortality_id: int) -> MortalityRow:
    """One mortality record. NotFound if there is no such record."""
    record = (
        MortalityRecord.objects.filter(pk=mortality_id).select_related("created_by").first()
    )
    if record is None:
        raise NotFound("Mortality record", mortality_id)
    died = QuarantineEvent.objects.filter(
        type=QuarantineEvent.Type.DIED, reference_id=record.pk
    ).exists()
    return _mortality_row({record.pk} if died else set())(record)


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
    initial = set(
        Batch.objects.filter(pk__in=set(batch_ids)).values_list("pk", flat=True)
    )
    # One query gives both the live total and the placed total.
    movement_rows = (
        BirdMovement.objects.filter(batch_id__in=initial)
        .values("batch_id")
        .order_by()
        .annotate(
            live=Sum("quantity"),
            placed=Sum("quantity", filter=Q(type__in=_PLACEMENT_TYPES)),
        )
    )
    live = {r["batch_id"]: r["live"] for r in movement_rows}
    placed_by = {r["batch_id"]: r["placed"] or 0 for r in movement_rows}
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
    for batch_id in initial:
        placed = placed_by.get(batch_id, 0)
        live_now = live.get(batch_id, 0)
        held = quarantined.get(batch_id, 0)
        figures[batch_id] = BatchFigures(
            batch_id=batch_id,
            live_quantity=live_now,
            quarantined_quantity=held,
            available_quantity=live_now - held,
            mortality_rate=_rate(died.get(batch_id, 0), placed),
            birds_placed=placed,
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
            died_back=Coalesce(Sum("quantity", filter=Q(type=Type.DIED_REVERSAL)), 0),
        )
    )
    found = {
        row["batch_id"]: QuarantineTotals(
            total_quarantined=row["start"] - row["void"],
            total_released=row["released"],
            total_died_in_quarantine=row["died"] - row["died_back"],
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
    change = _sum_by(
        QuarantineEvent.objects.filter(origin_id__in=starts), "origin_id", _QUARANTINE_SIGN
    )
    return {pk: quantity + change.get(pk, 0) for pk, quantity in starts.items()}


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
