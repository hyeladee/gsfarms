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
        *_placements(),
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


def _placements() -> list[IntegrityProblem]:
    """
    Every PLACEMENT_REVERSAL undoes a PLACEMENT of the same batch and the same
    number of birds. (The VOID audit entry is checked in _audit.)
    """
    Type = BirdMovement.Type
    placements = {
        pk: (batch_id, quantity)
        for pk, batch_id, quantity in BirdMovement.objects.filter(
            type=Type.PLACEMENT
        ).values_list("pk", "batch_id", "quantity")
    }
    reversals = list(
        BirdMovement.objects.filter(type=Type.PLACEMENT_REVERSAL).values_list(
            "pk", "batch_id", "quantity", "reference_id"
        )
    )
    orphan = [pk for pk, _, _, ref in reversals if ref not in placements]
    mismatch = [
        pk
        for pk, batch_id, quantity, ref in reversals
        if ref in placements and placements[ref] != (batch_id, -quantity)
    ]
    return collect(
        problem_for(
            "stock.placement_reversal_orphan",
            "placement reversals that undo no placement",
            orphan,
        ),
        problem_for(
            "stock.placement_reversal_mismatch",
            "placement reversals that differ from their placement",
            mismatch,
        ),
    )


def _quarantine_links() -> list[IntegrityProblem]:
    """RELEASE, DIED, DIED_REVERSAL and VOID events sit on their START's batch; DIED has its mortality, and a voided one has its reversal."""
    other_batch = QuarantineEvent.objects.filter(origin__isnull=False).exclude(
        batch_id=F("origin__batch_id")
    )
    Type = QuarantineEvent.Type
    died = list(
        QuarantineEvent.objects.filter(type=Type.DIED).values_list(
            "pk", "batch_id", "quantity", "reference_id"
        )
    )
    reversals = list(
        QuarantineEvent.objects.filter(type=Type.DIED_REVERSAL).values_list(
            "pk", "batch_id", "quantity", "reference_id"
        )
    )
    references = {r for *_, r in died + reversals if r is not None}
    mortalities = {
        pk: (batch_id, quantity, status)
        for pk, batch_id, quantity, status in MortalityRecord.objects.filter(
            pk__in=references
        ).values_list("pk", "batch_id", "quantity", "status")
    }
    reversed_ids = {reference for *_, reference in reversals}
    bad_died = []
    for pk, batch_id, quantity, reference in died:
        found = mortalities.get(reference)
        if found is None or found[:2] != (batch_id, quantity):
            bad_died.append(pk)
        elif (found[2] == MortalityRecord.Status.POSTED) == (reference in reversed_ids):
            # A standing death has no reversal; a voided one has exactly one.
            bad_died.append(pk)
    died_keys = {reference: (batch_id, quantity) for _, batch_id, quantity, reference in died}
    bad_reversals = [
        pk
        for pk, batch_id, quantity, reference in reversals
        if died_keys.get(reference) != (batch_id, quantity)
        or mortalities[reference][2] != MortalityRecord.Status.VOIDED
    ]
    return collect(
        problem_for(
            "quarantine.batch_mismatch",
            "quarantine events on a different batch from their START",
            other_batch.values_list("pk", flat=True),
        ),
        problem_for(
            "quarantine.died_without_mortality",
            "DIED events whose mortality record is missing, of another batch or quantity, or whose voided state does not match the reversal",
            bad_died,
        ),
        problem_for(
            "quarantine.reversal_without_death",
            "DIED_REVERSAL events with no matching DIED, or whose mortality is not voided",
            bad_reversals,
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


def _voided_placements() -> list[int]:
    return list(
        BirdMovement.objects.filter(
            type=BirdMovement.Type.PLACEMENT_REVERSAL
        ).values_list("reference_id", flat=True)
    )


def _audit() -> list[IntegrityProblem]:
    """Every row has a CREATE audit entry; every voided mortality or placement has a VOID entry."""

    def ids(model, **where):
        return list(model.objects.filter(**where).values_list("pk", flat=True))

    problems = []
    for entity, model in (
        ("PRODUCT", Product),
        ("BATCH", Batch),
        ("QUARANTINE_EVENT", QuarantineEvent),
    ):
        problems += audit_gaps(entity, ids(model), [], audit_actions(entity))
    # A placement that was taken back has its VOID entry, on the placement.
    problems += audit_gaps(
        "BIRD_MOVEMENT",
        ids(BirdMovement),
        ids(BirdMovement, type=BirdMovement.Type.PLACEMENT, pk__in=_voided_placements()),
        audit_actions("BIRD_MOVEMENT"),
    )
    problems += audit_gaps(
        "MORTALITY",
        ids(MortalityRecord),
        ids(MortalityRecord, status=MortalityRecord.Status.VOIDED),
        audit_actions("MORTALITY"),
    )
    return problems
