"""Farm services (architecture doc §5.3)."""

import datetime
import re
from functools import partial

from django.db import IntegrityError, transaction

from audit.services import CREATE, UPDATE, VOID, field_changes, log_event
from common.dates import clean_farm_date, today
from common.errors import Conflict, NotFound, ValidationFailed
from common.request_keys import clean_request_key, run_once
from common.transactions import require_transaction
from common.validators import (
    CODE_MAX_LENGTH,
    NAME_MAX_LENGTH,
    NOTES_MAX_LENGTH,
    REASON_MAX_LENGTH,
    clean_choice,
    clean_quantity,
    clean_reason,
    clean_signed_quantity,
    clean_text,
)
from farm.models import (
    NEGATIVE_TYPES,
    NO_REFERENCE_TYPES,
    POSITIVE_TYPES,
    Batch,
    BirdMovement,
    MortalityRecord,
    Product,
    QuarantineEvent,
)
from farm.selectors import (
    available_quantity,
    earliest_batch_activity,
    quarantine_remaining,
    quarantined_quantity,
)
from farm.shapes import BatchChanges, ProductChanges
from sales.selectors import batch_has_confirmed_sale
from users.services import authorize

_CODE_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
# The largest value a PositiveIntegerField can hold.
_MAX_ID = 2_147_483_647


def create_product(name: str, user, sku: str | None = None) -> Product:
    authorize(user, "farm.add_product")
    with transaction.atomic():
        fields = {"name": _clean_name(name), "sku": _clean_sku(sku)}
        _require_free(fields)
        try:
            # A nested block, so the duplicate check below can still query.
            with transaction.atomic():
                product = Product.objects.create(**fields)
        except IntegrityError:
            # Another request saved the same sku a moment ago.
            _require_free(fields)
            raise
        log_event(user, CREATE, product, {**fields, "is_active": True})
    return product


def update_product(product_id: int, changes: ProductChanges, user) -> Product:
    """A key left out is not changed. A sku sent as None or blank is cleared."""
    authorize(user, "farm.change_product")
    with transaction.atomic():
        product = Product.objects.select_for_update().filter(pk=product_id).first()
        if product is None:
            raise NotFound("Product", product_id)
        cleaned = _clean_changes(changes)
        before = {name: getattr(product, name) for name in cleaned}
        changed = {
            name: value for name, value in cleaned.items() if before[name] != value
        }
        if not changed:
            raise ValidationFailed("nothing_to_change", "Nothing was changed.")
        _require_free(changed, exclude_pk=product.pk)
        for name, value in changed.items():
            setattr(product, name, value)
        try:
            with transaction.atomic():
                product.save(update_fields=list(changed))
        except IntegrityError:
            _require_free(changed, exclude_pk=product.pk)
            raise
        log_event(user, UPDATE, product, field_changes(before, changed))
    return product


def _clean_name(value: str) -> str:
    return clean_text(value, "name", max_length=NAME_MAX_LENGTH, required=True)


def _clean_code(value: str | None, field: str, *, required: bool = False) -> str:
    """
    A sku or batch code: letters, digits, hyphen and underscore, saved in
    capitals. "" if none was given and none is required.
    """
    text = clean_text(value, field, max_length=CODE_MAX_LENGTH, required=required)
    if not text:
        return ""
    # Checked before upper(), which turns some other letters into ASCII ones.
    if not _CODE_PATTERN.fullmatch(text):
        raise ValidationFailed(
            f"invalid_{field}",
            "Use letters, digits, hyphen and underscore only, with no spaces.",
            field,
        )
    return text.upper()


def _clean_sku(value: str | None) -> str | None:
    return _clean_code(value, "sku") or None


def _clean_is_active(value: bool) -> bool:
    if not isinstance(value, bool):
        raise ValidationFailed("invalid_type", "Choose yes or no.", "is_active")
    return value


_CLEANERS = {
    "name": _clean_name,
    "sku": _clean_sku,
    "is_active": _clean_is_active,
}
# The only key that may be sent as None.
_CLEARABLE = {"sku"}


def _clean_changes(changes: ProductChanges) -> dict[str, str | bool | None]:
    cleaned = {}
    for name, value in changes.items():
        if name not in _CLEANERS:
            raise ValidationFailed("unknown_field", "This cannot be changed.", name)
        if value is None and name not in _CLEARABLE:
            raise ValidationFailed("required", "This field is required.", name)
        cleaned[name] = _CLEANERS[name](value)
    return cleaned


def _require_free(fields: dict[str, object], exclude_pk: int | None = None) -> None:
    """Refuse a sku another product has, and say whose it is."""
    sku = fields.get("sku")
    if sku is None:
        return
    other = Product.objects.exclude(pk=exclude_pk).filter(sku__iexact=sku).first()
    if other is not None:
        raise Conflict(
            "sku_taken", f"That SKU belongs to {other.name} (product {other.pk})."
        )


# ----------------------------------------------------------------- batches

_PLANNED = Batch.Status.PLANNED
_ACTIVE = Batch.Status.ACTIVE
_COMPLETED = Batch.Status.COMPLETED
_CANCELLED = Batch.Status.CANCELLED
# The status changes that are allowed (§2.4.3). Anything else is refused.
_ALLOWED_STATUS_CHANGES = {
    (_PLANNED, _ACTIVE),
    (_PLANNED, _CANCELLED),
    (_ACTIVE, _COMPLETED),
    (_ACTIVE, _CANCELLED),
}


def create_batch(
    product_id: int,
    code: str,
    initial_qty: int | None,
    start_date: datetime.date,
    user,
    notes: str | None = None,
    status: str = "ACTIVE",
    expected_quantity: int | None = None,
) -> Batch:
    """
    A batch holds no birds. If initial_qty is given, the first placement is
    posted too, dated the start date; so a batch that has not started cannot
    have one. expected_quantity is a planning note and is not stock.
    """
    authorize(user, "farm.add_batch")
    with transaction.atomic():
        fields = {
            "code": _clean_code(code, "code", required=True),
            "start_date": _require_date(start_date, "start_date"),
            "status": clean_choice(status, (_PLANNED, _ACTIVE), "status"),
            "notes": clean_text(notes, "notes", max_length=NOTES_MAX_LENGTH),
            "expected_quantity": (
                None
                if expected_quantity is None
                else clean_quantity(expected_quantity, "expected_quantity")
            ),
        }
        placed = None if initial_qty is None else clean_quantity(initial_qty, "initial_qty")
        if fields["start_date"] > today() and fields["status"] != _PLANNED:
            raise ValidationFailed(
                "start_in_future",
                "Only a planned batch can start in the future.",
                "start_date",
            )
        if placed is not None and fields["start_date"] > today():
            raise Conflict(
                "batch_not_started",
                "Birds can be placed only once the batch has started.",
            )
        product = Product.objects.filter(pk=product_id).first()
        if product is None:
            raise NotFound("Product", product_id)
        if not product.is_active:
            raise Conflict("product_inactive", "This product is not active.")
        _require_code_free(fields["code"])
        try:
            # A nested block, so the duplicate check below can still query.
            with transaction.atomic():
                batch = Batch.objects.create(product=product, **fields)
        except IntegrityError:
            # Another request saved the same code a moment ago.
            _require_code_free(fields["code"])
            raise
        if placed is not None:
            post_bird_movement(
                batch.pk,
                placed,
                BirdMovement.Type.PLACEMENT,
                None,
                fields["start_date"],
                user,
            )
        log_event(
            user,
            CREATE,
            batch,
            {
                "product_id": product.pk,
                "code": fields["code"],
                "initial_quantity": placed,
                "expected_quantity": fields["expected_quantity"],
                "start_date": fields["start_date"].isoformat(),
                "status": fields["status"],
                "notes": fields["notes"],
            },
        )
    return batch


_BATCH_FIELDS = (
    "product_id",
    "code",
    "start_date",
    "notes",
    "expected_quantity",
)


def update_batch(batch_id: int, changes: BatchChanges, user) -> Batch:
    """
    Edit a batch (§5.3). A key left out is not changed. Status has its own
    service. A closed batch is not edited. The start date cannot move past
    the earliest event still standing on the batch: void those first.
    """
    authorize(user, "farm.change_batch")
    with transaction.atomic():
        batch = acquire_batch_lock(batch_id)
        cleaned = {}
        for name, value in changes.items():
            if name not in _BATCH_FIELDS:
                raise ValidationFailed("unknown_field", "This cannot be changed.", name)
            if value is None and name not in ("notes", "expected_quantity"):
                raise ValidationFailed("required", "This field is required.", name)
            if name == "code":
                cleaned[name] = _clean_code(value, "code", required=True)
            elif name == "start_date":
                cleaned[name] = _require_date(value, "start_date")
            elif name == "notes":
                cleaned[name] = clean_text(value, "notes", max_length=NOTES_MAX_LENGTH)
            elif name == "expected_quantity":
                cleaned[name] = (
                    None if value is None else clean_quantity(value, "expected_quantity")
                )
            else:
                cleaned[name] = value
        if batch.status in (_COMPLETED, _CANCELLED):
            raise Conflict("batch_closed", f"A {batch.status} batch cannot be edited.")
        before = {name: getattr(batch, name) for name in cleaned}
        changed = {n: v for n, v in cleaned.items() if before[n] != v}
        if not changed:
            raise ValidationFailed("nothing_to_change", "Nothing was changed.")
        if "product_id" in changed:
            if (
                BirdMovement.objects.filter(batch_id=batch.pk).exists()
                or batch_has_confirmed_sale(batch.pk)
            ):
                raise Conflict(
                    "product_locked",
                    "The product cannot change once birds have been placed.",
                )
            product = Product.objects.filter(pk=changed["product_id"]).first()
            if product is None:
                raise NotFound("Product", changed["product_id"])
            if not product.is_active:
                raise Conflict("product_inactive", "This product is not active.")
        if "start_date" in changed:
            new = changed["start_date"]
            if batch.status == _ACTIVE and new > today():
                raise ValidationFailed(
                    "start_in_future",
                    "An active batch cannot start in the future.",
                    "start_date",
                )
            earliest = earliest_batch_activity(batch.pk)
            if earliest is not None and earliest < new:
                raise ValidationFailed(
                    "start_date_after_activity",
                    f"This batch has activity from {earliest.isoformat()}. "
                    "Void it first, or choose that date or earlier.",
                    "start_date",
                )
        if "code" in changed:
            _require_code_free(changed["code"], exclude_pk=batch.pk)
        for name, value in changed.items():
            setattr(batch, name, value)
        try:
            with transaction.atomic():
                batch.save(update_fields=list(changed))
        except IntegrityError:
            if "code" in changed:
                _require_code_free(changed["code"], exclude_pk=batch.pk)
            raise
        log_event(user, UPDATE, batch, field_changes(before, changed))
    return batch


def _require_started(batch: Batch) -> None:
    """Birds, deaths, corrections and quarantine need a batch that has begun."""
    if batch.start_date > today():
        raise Conflict(
            "batch_not_started",
            f"This batch starts on {batch.start_date.isoformat()}. "
            "Nothing can be recorded on it before then.",
        )


def place_birds(
    batch_id: int,
    qty: int,
    date: datetime.date | None,
    user,
    notes: str | None = None,
    request_key=None,
) -> BirdMovement:
    """Put birds into a batch (§5.3): a PLACEMENT. A batch can have several."""
    authorize(user, "farm.place_birds")
    quantity = clean_quantity(qty, "qty")
    key = clean_request_key(request_key)

    def work() -> BirdMovement:
        batch = acquire_batch_lock(batch_id)
        if batch.status in (_COMPLETED, _CANCELLED):
            raise Conflict(
                "batch_closed", f"Birds cannot be placed in a {batch.status} batch."
            )
        _require_started(batch)
        day = clean_farm_date(date, not_before=batch.start_date)
        return post_bird_movement(
            batch.pk,
            quantity,
            BirdMovement.Type.PLACEMENT,
            None,
            day,
            user,
            notes=notes,
            request_key=key,
        )

    return run_once(BirdMovement, key, work)


def void_placement(movement_id: int, reason: str, user) -> BirdMovement:
    """
    Take a placement back (§5.3), dated today. Refused if the birds are no
    longer there to take: they were sold, died or are in quarantine.
    """
    authorize(user, "farm.void_placement")
    why = clean_reason(reason, "reason")
    with transaction.atomic():
        placement = BirdMovement.objects.filter(pk=movement_id).first()
        if placement is None:
            raise NotFound("BirdMovement", movement_id)
        if placement.type != BirdMovement.Type.PLACEMENT:
            raise ValidationFailed(
                "not_a_placement", "That is not a placement of birds.", "movement_id"
            )
        acquire_batch_lock(placement.batch_id)
        if BirdMovement.objects.filter(
            type=BirdMovement.Type.PLACEMENT_REVERSAL, reference_id=placement.pk
        ).exists():
            raise Conflict("already_voided", "This placement is already voided.")
        if available_quantity(placement.batch_id) < placement.quantity:
            raise Conflict(
                "placement_birds_gone",
                "These birds are no longer all in the batch: some were sold, "
                "died or are in quarantine. Deal with those first.",
            )
        reversal = post_bird_movement(
            placement.batch_id,
            -placement.quantity,
            BirdMovement.Type.PLACEMENT_REVERSAL,
            placement.pk,
            today(),
            user,
            notes=why,
        )
        log_event(
            user,
            VOID,
            placement,
            {"void_reason": why, "reversal_id": reversal.pk},
        )
    return reversal


def change_batch_status(batch_id: int, new_status: str, user) -> Batch:
    authorize(user, "farm.change_batch")
    with transaction.atomic():
        new = clean_choice(new_status, Batch.Status.values, "new_status")
        batch = acquire_batch_lock(batch_id)
        old = batch.status
        if new == old:
            raise ValidationFailed("nothing_to_change", "Nothing was changed.")
        if (old, new) not in _ALLOWED_STATUS_CHANGES:
            raise Conflict(
                "status_change_not_allowed", f"A {old} batch cannot become {new}."
            )
        if new == _ACTIVE and batch.start_date > today():
            raise Conflict(
                "start_in_future", "The batch cannot be active before its start date."
            )
        if new == _COMPLETED and (
            available_quantity(batch.pk) != 0 or quarantined_quantity(batch.pk) != 0
        ):
            raise Conflict(
                "stock_left",
                "A batch can be completed only when no birds are left to sell "
                "and none are in quarantine.",
            )
        if new == _CANCELLED and batch_has_confirmed_sale(batch.pk):
            raise Conflict(
                "batch_has_sales",
                "A batch that a confirmed sale uses cannot be cancelled.",
            )
        batch.status = new
        batch.save(update_fields=["status"])
        log_event(user, UPDATE, batch, field_changes({"status": old}, {"status": new}))
    return batch


def acquire_batch_lock(batch_id: int) -> Batch:
    """
    Lock the batch row until the caller's transaction ends, so two requests
    cannot both spend the same birds (§2.1, principle 7). Internal: no
    permission check. Call it before reading any stock figure you will act on.
    """
    require_transaction()
    batch = Batch.objects.select_for_update().filter(pk=batch_id).first()
    if batch is None:
        raise NotFound("Batch", batch_id)
    return batch


def post_bird_movement(
    batch_id: int,
    signed_qty: int,
    move_type: str,
    reference_id: int | None,
    date: datetime.date,
    user,
    notes: str | None = None,
    request_key=None,
) -> BirdMovement:
    """
    The only way to write a bird movement (§5.3). Internal: no permission
    check, and it refuses to run outside a transaction. `date` is the business
    date of the event, given by the calling service. `request_key` is passed
    only by adjust_stock (§2.4.6).
    """
    require_transaction()
    kind = clean_choice(move_type, BirdMovement.Type.values, "type")
    quantity = clean_signed_quantity(signed_qty, "signed_qty")
    if (kind in POSITIVE_TYPES and quantity < 0) or (
        kind in NEGATIVE_TYPES and quantity > 0
    ):
        raise ValidationFailed(
            "wrong_sign",
            f"A {kind} movement must be "
            f"{'positive' if kind in POSITIVE_TYPES else 'negative'}.",
            "signed_qty",
        )
    reference = _clean_reference(kind, reference_id)
    day = _require_date(date, "date")
    text = clean_text(notes, "notes", max_length=NOTES_MAX_LENGTH)
    key = clean_request_key(request_key)
    if not Batch.objects.filter(pk=batch_id).exists():
        raise NotFound("Batch", batch_id)
    movement = BirdMovement.objects.create(
        batch_id=batch_id,
        quantity=quantity,
        type=kind,
        reference_id=reference,
        date=day,
        notes=text,
        created_by=user,
        request_key=key,
    )
    # The last line of defence for stock (§5.3). Callers check first, under the
    # batch lock, so reaching this means a bug or a missing lock.
    if available_quantity(batch_id) < 0:
        raise Conflict("insufficient_stock", "There are not enough birds available.")
    log_event(
        user,
        CREATE,
        movement,
        {
            "batch_id": batch_id,
            "quantity": quantity,
            "type": kind,
            "reference_id": reference,
            "date": day.isoformat(),
            "notes": text,
        },
    )
    return movement


def record_mortality(
    batch_id: int,
    qty: int,
    date: datetime.date | None,
    user,
    cause: str | None = None,
    cause_category: str = "UNKNOWN",
    from_quarantine_id: int | None = None,
    request_key=None,
) -> MortalityRecord:
    """
    Record birds that died (§5.3). Normally they come out of the available
    stock. If they were in quarantine, from_quarantine_id is the START of the
    incident they were in, and they come out of that incident instead.
    """
    authorize(user, "farm.record_mortality")
    quantity = clean_quantity(qty, "qty")
    category = clean_choice(
        cause_category, MortalityRecord.CauseCategory.values, "cause_category"
    )
    text = clean_text(cause, "cause", max_length=REASON_MAX_LENGTH) or None

    def work() -> MortalityRecord:
        batch = acquire_batch_lock(batch_id)
        _require_started(batch)
        start = None
        if from_quarantine_id is not None:
            start = _get_start(from_quarantine_id, "from_quarantine_id")
            if start.batch_id != batch.pk:
                raise ValidationFailed(
                    "invalid_quarantine",
                    "That quarantine belongs to another batch.",
                    "from_quarantine_id",
                )
        # Birds cannot die in quarantine before the quarantine began. The
        # START date is never before the batch start date.
        day = clean_farm_date(
            date, not_before=batch.start_date if start is None else start.date
        )
        if start is not None:
            if quantity > quarantine_remaining(start.pk):
                raise Conflict(
                    "insufficient_quarantine",
                    "There are not that many birds left in that quarantine.",
                )
        elif quantity > available_quantity(batch.pk):
            raise Conflict(
                "insufficient_stock", "There are not enough birds available."
            )
        record = MortalityRecord.objects.create(
            batch=batch,
            quantity=quantity,
            date=day,
            cause=text,
            cause_category=category,
            created_by=user,
            request_key=clean_request_key(request_key),
        )
        if start is not None:
            # First, so that available stock never passes through a negative
            # figure (§5.3).
            _write_quarantine_event(
                user,
                batch.pk,
                QuarantineEvent.Type.DIED,
                quantity,
                day,
                origin=start,
                reference_id=record.pk,
            )
        post_bird_movement(
            batch.pk,
            -quantity,
            BirdMovement.Type.MORTALITY,
            record.pk,
            day,
            user,
        )
        details = {
            "batch_id": batch.pk,
            "quantity": quantity,
            "date": day.isoformat(),
            "cause": text,
            "cause_category": category,
        }
        if start is not None:
            details["from_quarantine_id"] = start.pk
        log_event(user, CREATE, record, details)
        return record

    return run_once(MortalityRecord, request_key, work)


def void_mortality(mortality_id: int, reason: str, user) -> MortalityRecord:
    """
    Void a mortality recorded by mistake and put its birds back (§5.3). If the
    birds died in quarantine, they go back into that quarantine (a DIED_REVERSAL
    event), so they can be released or recorded again.
    """
    authorize(user, "farm.void_mortality")
    why = clean_reason(reason, "reason")
    with transaction.atomic():
        found = MortalityRecord.objects.filter(pk=mortality_id).first()
        if found is None:
            raise NotFound("MortalityRecord", mortality_id)
        # The batch lock first, as everywhere (§2.1, principle 7). Then read
        # the record again, because it may have been voided while we waited.
        acquire_batch_lock(found.batch_id)
        record = MortalityRecord.objects.select_for_update().get(pk=mortality_id)
        if record.status != MortalityRecord.Status.POSTED:
            raise Conflict("already_voided", "This record is already voided.")
        died = (
            QuarantineEvent.objects.select_related("origin")
            .filter(type=QuarantineEvent.Type.DIED, reference_id=record.pk)
            .first()
        )
        # The stock goes up first, then the quarantine takes the birds back, so
        # the available figure never dips below zero on the way.
        post_bird_movement(
            record.batch_id,
            record.quantity,
            BirdMovement.Type.MORTALITY_REVERSAL,
            record.pk,
            today(),
            user,
        )
        if died is not None:
            _write_quarantine_event(
                user,
                record.batch_id,
                QuarantineEvent.Type.DIED_REVERSAL,
                died.quantity,
                today(),
                origin=died.origin,
                reason=why,
                reference_id=record.pk,
            )
        record.mark_voided(user=user, reason=why)
        log_event(
            user,
            VOID,
            record,
            {"status": {"from": "POSTED", "to": "VOIDED"}, "void_reason": why},
        )
    return record


def adjust_stock(
    batch_id: int,
    signed_qty: int,
    reason: str,
    user,
    date: datetime.date | None = None,
    request_key=None,
) -> BirdMovement:
    """A manual stock correction, such as a recount (§5.3)."""
    authorize(user, "farm.adjust_stock")
    quantity = clean_signed_quantity(signed_qty, "signed_qty")
    why = clean_reason(reason, "reason")
    key = clean_request_key(request_key)

    def work() -> BirdMovement:
        batch = acquire_batch_lock(batch_id)
        _require_started(batch)
        day = clean_farm_date(date, not_before=batch.start_date)
        if quantity < 0 and available_quantity(batch.pk) + quantity < 0:
            raise Conflict(
                "insufficient_stock", "There are not enough birds available."
            )
        return post_bird_movement(
            batch.pk,
            quantity,
            BirdMovement.Type.ADJUSTMENT,
            None,
            day,
            user,
            notes=why,
            request_key=key,
        )

    return run_once(BirdMovement, key, work)


def quarantine_stock(
    batch_id: int,
    qty: int,
    reason: str,
    user,
    date: datetime.date | None = None,
    request_key=None,
) -> QuarantineEvent:
    """Start a quarantine by hand (§5.3). The permission is checked here."""
    authorize(user, "farm.quarantine_stock")
    return run_once(
        QuarantineEvent,
        request_key,
        lambda: start_quarantine(
            batch_id, qty, reason, None, date, user, request_key=request_key
        ),
    )


def start_quarantine(
    batch_id: int,
    qty: int,
    reason: str,
    reference_id: int | None,
    date: datetime.date | None,
    user,
    request_key=None,
) -> QuarantineEvent:
    """
    Write a START event (§5.3). Internal: no permission check, and it refuses
    to run outside a transaction. No bird moves, so live stock is unchanged.
    reference_id is the SaleReturnItem for returned birds, else None.
    """
    require_transaction()
    quantity = clean_quantity(qty, "qty")
    why = clean_reason(reason, "reason")
    reference = (
        None
        if reference_id is None
        else _clean_reference(QuarantineEvent.Type.START, reference_id)
    )
    key = clean_request_key(request_key)
    batch = acquire_batch_lock(batch_id)
    _require_started(batch)
    day = clean_farm_date(date, not_before=batch.start_date)
    if quantity > available_quantity(batch.pk):
        raise Conflict("insufficient_stock", "There are not enough birds available.")
    return _write_quarantine_event(
        user,
        batch.pk,
        QuarantineEvent.Type.START,
        quantity,
        day,
        reason=why,
        reference_id=reference,
        request_key=key,
    )


def void_quarantine(start_event_id: int, reference_id: int, user) -> QuarantineEvent:
    """
    Cancel a whole untouched incident (§5.3). Internal: called only by
    sales.void_return, which posts the matching RETURN_REVERSAL itself.
    """
    require_transaction()
    reference = _clean_reference(QuarantineEvent.Type.VOID, reference_id)
    start = _get_start(start_event_id, "start_event_id")
    acquire_batch_lock(start.batch_id)
    if quarantine_remaining(start.pk) != start.quantity:
        raise Conflict(
            "quarantine_touched",
            "Some of these birds have already left quarantine.",
        )
    return _write_quarantine_event(
        user,
        start.batch_id,
        QuarantineEvent.Type.VOID,
        start.quantity,
        today(),
        origin=start,
        reference_id=reference,
    )


def release_quarantine(
    start_event_id: int,
    qty: int,
    user,
    date: datetime.date | None = None,
    request_key=None,
) -> QuarantineEvent:
    """Release birds from one incident back to sellable stock (§5.3)."""
    authorize(user, "farm.release_quarantine")
    quantity = clean_quantity(qty, "qty")
    key = clean_request_key(request_key)

    def work() -> QuarantineEvent:
        start = _get_start(start_event_id, "start_event_id")
        acquire_batch_lock(start.batch_id)
        day = clean_farm_date(date, not_before=start.date)
        if quantity > quarantine_remaining(start.pk):
            raise Conflict(
                "insufficient_quarantine",
                "There are not that many birds left in that quarantine.",
            )
        return _write_quarantine_event(
            user,
            start.batch_id,
            QuarantineEvent.Type.RELEASE,
            quantity,
            day,
            origin=start,
            request_key=key,
        )

    return run_once(QuarantineEvent, key, work)


def _get_start(event_id: int, field: str) -> QuarantineEvent:
    """The START event with this id. The events never change, so no lock."""
    event = QuarantineEvent.objects.filter(pk=event_id).first()
    if event is None:
        raise NotFound("QuarantineEvent", event_id)
    if event.type != QuarantineEvent.Type.START:
        raise ValidationFailed(
            "not_a_quarantine_start", "That is not the start of a quarantine.", field
        )
    return event


def _write_quarantine_event(
    user,
    batch_id: int,
    kind: str,
    quantity: int,
    day: datetime.date,
    *,
    origin: QuarantineEvent | None = None,
    reason: str = "",
    reference_id: int | None = None,
    request_key=None,
) -> QuarantineEvent:
    """The one place a quarantine event is written, so each one is audited."""
    event = QuarantineEvent.objects.create(
        batch_id=batch_id,
        type=kind,
        quantity=quantity,
        origin=origin,
        date=day,
        reason=reason,
        reference_id=reference_id,
        created_by=user,
        request_key=request_key,
    )
    log_event(
        user,
        CREATE,
        event,
        {
            "batch_id": batch_id,
            "type": kind,
            "quantity": quantity,
            "origin_id": None if origin is None else origin.pk,
            "date": day.isoformat(),
            "reason": reason,
            "reference_id": reference_id,
        },
    )
    return event


def _clean_reference(kind: str, reference_id: int | None) -> int | None:
    if kind in NO_REFERENCE_TYPES:
        if reference_id is not None:
            raise ValidationFailed(
                "reference_not_allowed",
                f"A {kind} entry has no reference.",
                "reference_id",
            )
        return None
    if reference_id is None:
        raise ValidationFailed(
            "reference_required",
            f"A {kind} entry needs the record that caused it.",
            "reference_id",
        )
    if (
        isinstance(reference_id, bool)
        or not isinstance(reference_id, int)
        or not 1 <= reference_id <= _MAX_ID
    ):
        raise ValidationFailed("invalid_type", "Enter a whole number.", "reference_id")
    return reference_id


def _require_date(value: datetime.date, field: str) -> datetime.date:
    # datetime is a subclass of date, and must not slip through.
    if isinstance(value, datetime.datetime) or not isinstance(value, datetime.date):
        raise ValidationFailed("invalid_type", "Enter a date.", field)
    return value


def _require_code_free(code: str, exclude_pk: int | None = None) -> None:
    """Refuse a batch code another batch has, and say which batch."""
    other = Batch.objects.exclude(pk=exclude_pk).filter(code__iexact=code).first()
    if other is not None:
        raise Conflict(
            "code_taken", f"That batch code is already used (batch {other.pk})."
        )
