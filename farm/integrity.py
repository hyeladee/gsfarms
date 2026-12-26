"""
The integrity check for the farm tables (architecture doc §2.4.4 and §2.4.8).

Read-only. Called through `farm.selectors.integrity_problems()`, which is why
this module imports the selectors (and not the other way round at load time).
"""

from django.db.models import Count, F, Sum

from audit.selectors import audit_actions
from common.dates import today
from common.integrity import IntegrityProblem, audit_gaps, collect, problem_for
from farm import selectors
from farm.models import (
    Batch,
    BirdMovement,
    MortalityRecord,
    Product,
    QuarantineEvent,
)


def find_problems() -> list[IntegrityProblem]:
    return [
        *_stock(),
        *_initial_movements(),
        *_quarantine_links(),
        *_dates(),
        *_audit(),
    ]


def _stock() -> list[IntegrityProblem]:
    """Stock never goes below zero, and available never exceeds live."""
    figures = selectors.batch_figures(Batch.objects.values_list("pk", flat=True))
    start_ids = QuarantineEvent.objects.filter(
        type=QuarantineEvent.Type.START
    ).values_list("pk", flat=True)
    remaining = selectors.quarantine_remaining_many(start_ids)
    return collect(
        problem_for(
            "stock.live_negative",
            "batches with a negative live quantity",
            [f.batch_id for f in figures.values() if f.live_quantity < 0],
        ),
        problem_for(
            "stock.quarantined_negative",
            "batches with a negative quarantined quantity",
            [f.batch_id for f in figures.values() if f.quarantined_quantity < 0],
        ),
        problem_for(
            "stock.available_negative",
            "batches with a negative available quantity",
            [f.batch_id for f in figures.values() if f.available_quantity < 0],
        ),
        problem_for(
            "stock.available_above_live",
            "batches whose available quantity is above the live quantity",
            [
                f.batch_id
                for f in figures.values()
                if f.available_quantity > f.live_quantity
            ],
        ),
        problem_for(
            "quarantine.remaining_negative",
            "quarantine incidents with more birds taken out than put in",
            [pk for pk, left in remaining.items() if left < 0],
        ),
    )


def _initial_movements() -> list[IntegrityProblem]:
    """Each batch has exactly one INITIAL movement, equal to its initial_quantity."""
    initial = dict(Batch.objects.values_list("pk", "initial_quantity"))
    rows = (
        BirdMovement.objects.filter(type=BirdMovement.Type.INITIAL)
        .values("batch_id")
        .order_by()
        .annotate(n=Count("pk"), birds=Sum("quantity"))
    )
    found = {row["batch_id"]: (row["n"], row["birds"]) for row in rows}
    missing = [pk for pk in initial if pk not in found]
    several = [pk for pk, (n, _) in found.items() if n > 1]
    wrong = [
        pk
        for pk, (n, birds) in found.items()
        if n == 1 and birds != initial.get(pk)
    ]
    return collect(
        problem_for("stock.initial_missing", "batches with no INITIAL movement", missing),
        problem_for(
            "stock.initial_repeated", "batches with more than one INITIAL movement", several
        ),
        problem_for(
            "stock.initial_mismatch",
            "batches whose INITIAL movement differs from initial_quantity",
            wrong,
        ),
    )


def _quarantine_links() -> list[IntegrityProblem]:
    """RELEASE, DIED and VOID events sit on their START's batch; DIED has its mortality."""
    other_batch = QuarantineEvent.objects.filter(origin__isnull=False).exclude(
        batch_id=F("origin__batch_id")
    )
    died = list(
        QuarantineEvent.objects.filter(type=QuarantineEvent.Type.DIED).values_list(
            "pk", "batch_id", "quantity", "reference_id"
        )
    )
    mortalities = {
        pk: (batch_id, quantity, status)
        for pk, batch_id, quantity, status in MortalityRecord.objects.filter(
            pk__in={reference for *_, reference in died if reference is not None}
        ).values_list("pk", "batch_id", "quantity", "status")
    }
    bad_died = []
    for pk, batch_id, quantity, reference in died:
        found = mortalities.get(reference)
        if found is None or found != (batch_id, quantity, MortalityRecord.Status.POSTED):
            bad_died.append(pk)
    return collect(
        problem_for(
            "quarantine.batch_mismatch",
            "quarantine events on a different batch from their START",
            other_batch.values_list("pk", flat=True),
        ),
        problem_for(
            "quarantine.died_without_mortality",
            "DIED events whose mortality record is missing, voided, or of another batch or quantity",
            bad_died,
        ),
    )


def _dates() -> list[IntegrityProblem]:
    """Nothing is dated after today."""
    day = today()
    return collect(
        problem_for(
            "dates.future",
            "bird movements dated after today",
            BirdMovement.objects.filter(date__gt=day).values_list("pk", flat=True),
        ),
        problem_for(
            "dates.future",
            "quarantine events dated after today",
            QuarantineEvent.objects.filter(date__gt=day).values_list("pk", flat=True),
        ),
        problem_for(
            "dates.future",
            "mortality records dated after today",
            MortalityRecord.objects.filter(date__gt=day).values_list("pk", flat=True),
        ),
    )


def _audit() -> list[IntegrityProblem]:
    """Every row has a CREATE audit entry; every voided mortality has a VOID entry."""

    def ids(model, **where):
        return list(model.objects.filter(**where).values_list("pk", flat=True))

    problems = []
    for entity, model in (
        ("PRODUCT", Product),
        ("BATCH", Batch),
        ("BIRD_MOVEMENT", BirdMovement),
        ("QUARANTINE_EVENT", QuarantineEvent),
    ):
        problems += audit_gaps(entity, ids(model), [], audit_actions(entity))
    problems += audit_gaps(
        "MORTALITY",
        ids(MortalityRecord),
        ids(MortalityRecord, status=MortalityRecord.Status.VOIDED),
        audit_actions("MORTALITY"),
    )
    return problems
