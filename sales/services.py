"""Sale services (architecture doc §6.3)."""

import datetime
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from audit.services import (
    CANCEL,
    CONFIRM,
    CREATE,
    DELETE,
    UPDATE,
    VOID,
    field_changes,
    log_event,
)
from common.dates import clean_farm_date, clean_money_date, today
from common.errors import Conflict, NotFound, ValidationFailed
from common.request_keys import clean_request_key, run_once
from common.transactions import require_transaction
from common.validators import (
    NOTES_MAX_LENGTH,
    REASON_MIN_LENGTH,
    clean_choice,
    clean_money,
    clean_quantity,
    clean_reason,
    clean_text,
)
from crm.selectors import customer_exists
from farm.selectors import (
    available_quantity,
    get_batch,
    get_product,
    return_quarantine_start,
)
from farm.services import (
    acquire_batch_lock,
    post_bird_movement,
    start_quarantine,
    void_quarantine,
)
from finance.services import acquire_period_lock
from sales.models import (
    CustomerOpeningBalance,
    Sale,
    SaleAdjustment,
    SaleItem,
    SaleReturn,
    SaleReturnItem,
)
from sales.selectors import (
    amount_paid,
    amount_refunded,
    batch_ids,
    opening_balance_paid,
    outstanding_balance,
    quantity_on_sale,
    returnable_quantity,
    subtotal,
    total,
)
from sales.shapes import (
    DraftSaleChanges,
    OpeningBalanceInfo,
    ReturnLine,
    SaleInfo,
    SaleItemChanges,
)
from users.services import authorize

# The only keys the update services accept (§1.3.3).
_DRAFT_CHANGEABLE = {"customer_id", "channel", "discount"}
_ITEM_CHANGEABLE = {"quantity", "unit_price"}


def create_draft_sale(
    customer_id: int, user, channel: str = Sale.Channel.DIRECT, request_key=None
) -> Sale:
    """A new DRAFT sale with no items and no discount. The system makes its number."""
    authorize(user, "sales.add_sale")
    customer = _clean_id(customer_id, "customer_id")
    chosen = clean_choice(channel, Sale.Channel.values, "channel")
    key = clean_request_key(request_key)

    def work() -> Sale:
        _require_customer(customer)
        sale = Sale.objects.create(
            customer_id=customer,
            channel=chosen,
            status=Sale.Status.DRAFT,
            created_by=user,
            request_key=key,
        )
        # The id is known only now. The number is never typed in or reused,
        # because ids are never reused.
        sale.sale_number = f"S-{sale.pk:06d}"
        sale.save(update_fields=["sale_number"])
        log_event(
            user,
            CREATE,
            sale,
            {
                "sale_number": sale.sale_number,
                "customer_id": customer,
                "channel": chosen,
            },
        )
        return sale

    return run_once(Sale, request_key, work)


def update_draft_sale(sale_id: int, changes: DraftSaleChanges, user) -> Sale:
    """
    Change the customer, channel or discount of a DRAFT sale. A key left out is
    not changed. An update that changes nothing is refused.
    """
    authorize(user, "sales.change_sale")
    with transaction.atomic():
        sale = _lock_draft(sale_id)
        cleaned = _clean_draft_changes(changes)
        before = {name: getattr(sale, name) for name in cleaned}
        changed = {name: value for name, value in cleaned.items() if before[name] != value}
        if not changed:
            raise ValidationFailed("nothing_to_change", "Nothing was changed.")
        if "customer_id" in changed:
            _require_customer(changed["customer_id"])
        if "discount" in changed and changed["discount"] > subtotal(sale.pk):
            raise ValidationFailed(
                "discount_too_large",
                "The discount cannot be more than the subtotal.",
                "discount",
            )
        for name, value in changed.items():
            setattr(sale, name, value)
        sale.save(update_fields=list(changed))
        log_event(user, UPDATE, sale, field_changes(before, changed))
    return sale


def add_sale_item(
    sale_id: int,
    product_id: int,
    batch_id: int,
    qty: int,
    unit_price: Decimal,
    user,
) -> SaleItem:
    """
    Add a line to a DRAFT sale. The stock is checked now as well as at
    confirmation (§6.3): the sale's lines for this batch, added together, may
    not be more than the batch has available. A draft does not reserve birds,
    so confirm_sale checks again.
    """
    authorize(user, "sales.change_sale")
    product = _clean_id(product_id, "product_id")
    batch = _clean_id(batch_id, "batch_id")
    quantity = clean_quantity(qty, "qty")
    price = clean_money(unit_price, "unit_price", allow_zero=True)
    with transaction.atomic():
        sale = _lock_draft(sale_id)
        product_info = get_product(product)
        if product_info is None:
            raise NotFound("Product", product)
        batch_info = get_batch(batch)
        if batch_info is None:
            raise NotFound("Batch", batch)
        if not product_info.is_active:
            raise Conflict("product_not_active", "That product is not active.")
        if batch_info.status != "ACTIVE":
            raise Conflict("batch_not_active", "Only an active batch can be sold from.")
        if batch_info.product_id != product:
            raise ValidationFailed(
                "batch_product_mismatch",
                "That batch is not a batch of this product.",
                "batch_id",
            )
        _require_stock(sale.pk, batch, quantity)
        item = SaleItem.objects.create(
            sale=sale, product_id=product, batch_id=batch, quantity=quantity, unit_price=price
        )
        log_event(
            user,
            CREATE,
            item,
            {
                "sale_id": sale.pk,
                "product_id": product,
                "batch_id": batch,
                "quantity": quantity,
                "unit_price": f"{price:.2f}",
            },
        )
    return item


def update_sale_item(
    sale_id: int, item_id: int, changes: SaleItemChanges, user
) -> SaleItem:
    """
    Change the quantity or unit price of a line of a DRAFT sale. To sell
    another product or batch, remove the line and add a new one. A key left out
    is not changed, and an update that changes nothing is refused. A change of
    quantity must fit the stock, even when it lowers the line.
    """
    authorize(user, "sales.change_sale")
    with transaction.atomic():
        sale = _lock_draft(sale_id)
        item = _get_item(sale.pk, item_id)
        cleaned = _clean_item_changes(changes)
        before = {name: getattr(item, name) for name in cleaned}
        changed = {name: value for name, value in cleaned.items() if before[name] != value}
        if not changed:
            raise ValidationFailed("nothing_to_change", "Nothing was changed.")
        quantity = changed.get("quantity", item.quantity)
        price = changed.get("unit_price", item.unit_price)
        # Any change of quantity is checked, up or down, so the line fits the
        # stock as it is now. A price change alone is not a stock question.
        if "quantity" in changed:
            _require_stock(sale.pk, item.batch_id, quantity - item.quantity)
        new_subtotal = subtotal(sale.pk) - item.quantity * item.unit_price + quantity * price
        _require_discount_fits(sale, new_subtotal)
        for name, value in changed.items():
            setattr(item, name, value)
        item.save(update_fields=list(changed))
        log_event(user, UPDATE, item, field_changes(before, changed))
    return item


def remove_sale_item(sale_id: int, item_id: int, user) -> Sale:
    """
    Take a line off a DRAFT sale and return the sale. This is the only hard
    delete in the system: a draft has not touched stock or money (§2.1,
    principle 4).
    """
    authorize(user, "sales.change_sale")
    with transaction.atomic():
        sale = _lock_draft(sale_id)
        item = _get_item(sale.pk, item_id)
        _require_discount_fits(sale, subtotal(sale.pk) - item.quantity * item.unit_price)
        # Logged first: after delete() the row has no id to log against.
        log_event(
            user,
            DELETE,
            item,
            {
                "sale_id": sale.pk,
                "product_id": item.product_id,
                "batch_id": item.batch_id,
                "quantity": item.quantity,
                "unit_price": f"{item.unit_price:.2f}",
            },
        )
        item.delete()
    return sale


def confirm_sale(
    sale_id: int, user, date: datetime.date | None = None
) -> Sale:
    """
    Confirm a DRAFT sale: the birds leave stock (§6.3). Everything below is one
    transaction, so a failure anywhere, even on the last item, undoes it all.

    Lock order (§2.1, principle 7): the period lock, then the Sale row, then
    the batches in ascending id. Stock is checked as it is now, not as it was
    on `date`.
    """
    authorize(user, "sales.confirm_sale")
    with transaction.atomic():
        locked_until = acquire_period_lock()
        sale = _lock_draft(sale_id)
        items = list(SaleItem.objects.filter(sale=sale).order_by("pk"))
        if not items:
            raise Conflict("no_items", "A sale needs at least one item.")
        _require_customer(sale.customer_id)
        sale_subtotal = subtotal(sale.pk)
        _require_discount_fits(sale, sale_subtotal)
        if total(sale.pk) <= 0:
            raise Conflict(
                "sale_has_no_value",
                "A sale must be worth more than zero. Birds that leave for free "
                "are recorded as a stock adjustment, with a note.",
            )
        ids = batch_ids(sale.pk)
        # A batch cannot start later (V1 never changes start_date), so reading
        # it before the batch locks is safe.
        latest_start = max(_require_batch(batch).start_date for batch in ids)
        day = clean_money_date(
            date, "date", locked_until=locked_until, not_before=latest_start
        )
        for batch in ids:
            acquire_batch_lock(batch)
        for item in items:
            product_info = get_product(item.product_id)
            batch_info = get_batch(item.batch_id)
            if product_info is None or not product_info.is_active:
                raise Conflict("product_not_active", "That product is not active.")
            if batch_info is None or batch_info.status != "ACTIVE":
                raise Conflict(
                    "batch_not_active", "Only an active batch can be sold from."
                )
            if batch_info.product_id != item.product_id:
                raise ValidationFailed(
                    "batch_product_mismatch",
                    "That batch is not a batch of this product.",
                    "batch_id",
                )
        # The batch's total across all items, not item by item: two items of
        # 60 on a batch with 100 each pass alone and fail together.
        for batch in ids:
            _require_stock(sale.pk, batch, 0)
        sale.status = Sale.Status.CONFIRMED
        sale.date = day
        sale.confirmed_at = timezone.now()
        sale.save(update_fields=["status", "date", "confirmed_at"])
        for item in items:
            post_bird_movement(
                item.batch_id, -item.quantity, "SALE", item.pk, day, user
            )
        log_event(
            user,
            CONFIRM,
            sale,
            {
                "status": [Sale.Status.DRAFT, Sale.Status.CONFIRMED],
                "date": day.isoformat(),
                "total": f"{total(sale.pk):.2f}",
                "items": len(items),
            },
        )
    return sale


def cancel_sale(sale_id: int, reason: str, user) -> Sale:
    """
    Cancel a sale that never really happened (§6.3). A draft can always be
    cancelled. A confirmed sale can be cancelled only when nothing is left
    paid, and no return or adjustment is posted: void or refund those first.
    The birds go back to stock through one SALE_REVERSAL per line, dated today.
    Needs no request_key: a second cancel is already refused.

    Lock order (§2.1, principle 7): the Sale row, then the batches in
    ascending id.
    """
    authorize(user, "sales.cancel_sale")
    sale_id = _clean_id(sale_id, "sale_id")
    why = clean_reason(reason, "reason")
    with transaction.atomic():
        sale = Sale.objects.select_for_update().filter(pk=sale_id).first()
        if sale is None:
            raise NotFound("Sale", sale_id)
        if sale.status == Sale.Status.CANCELLED:
            raise Conflict("already_cancelled", "This sale is already cancelled.")
        was = sale.status
        if was == Sale.Status.CONFIRMED:
            if amount_paid(sale.pk) - amount_refunded(sale.pk) != 0:
                raise Conflict(
                    "sale_has_payments",
                    "Money has been paid on this sale. Refund it first.",
                )
            if SaleReturn.objects.filter(
                sale=sale, status=SaleReturn.Status.POSTED
            ).exists():
                raise Conflict(
                    "sale_has_returns",
                    "Birds were returned on this sale. Void the return first.",
                )
            if SaleAdjustment.objects.filter(
                sale=sale, status=SaleAdjustment.Status.POSTED
            ).exists():
                raise Conflict(
                    "sale_has_adjustments",
                    "This sale has an adjustment. Void it first.",
                )
            items = list(SaleItem.objects.filter(sale=sale).order_by("pk"))
            for batch in batch_ids(sale.pk):
                acquire_batch_lock(batch)
            for item in items:
                post_bird_movement(
                    item.batch_id, item.quantity, "SALE_REVERSAL", item.pk, today(), user
                )
        sale.status = Sale.Status.CANCELLED
        sale.cancelled_at = timezone.now()
        sale.cancelled_by = user
        sale.cancel_reason = why
        sale.save(
            update_fields=["status", "cancelled_at", "cancelled_by", "cancel_reason"]
        )
        log_event(
            user,
            CANCEL,
            sale,
            {"status": [was, Sale.Status.CANCELLED], "cancel_reason": why},
        )
    return sale


def record_return(
    sale_id: int,
    items: list[ReturnLine],
    date: datetime.date | None,
    reason: str,
    user,
    notes: str | None = None,
    request_key=None,
) -> SaleReturn:
    """
    Record birds coming back from a customer (§6.3). They return to the batch
    they were sold from and go straight into quarantine. No money moves.

    Lock order (§2.1, principle 7): the Sale row, then the batches in
    ascending id.
    """
    authorize(user, "sales.record_return")
    sale_id = _clean_id(sale_id, "sale_id")
    lines = _clean_return_lines(items)
    why = clean_reason(reason, "reason")
    text = clean_text(notes, "notes", max_length=NOTES_MAX_LENGTH) or None
    key = clean_request_key(request_key)

    def work() -> SaleReturn:
        sale = Sale.objects.select_for_update().filter(pk=sale_id).first()
        if sale is None:
            raise NotFound("Sale", sale_id)
        if sale.status != Sale.Status.CONFIRMED:
            raise Conflict(
                "sale_not_confirmed", "Only a confirmed sale can have returns."
            )
        sold = []
        for line in lines:
            item = _get_item(sale.pk, line.sale_item_id)
            left = returnable_quantity(item.pk)
            if line.quantity > left:
                raise Conflict(
                    "return_exceeds_sold",
                    f"Only {left} birds of this line can still be returned.",
                )
            sold.append((item, line.quantity))
        day = clean_farm_date(date, not_before=sale.date)
        for batch in sorted({item.batch_id for item, _ in sold}):
            acquire_batch_lock(batch)
        record = SaleReturn.objects.create(
            sale=sale,
            date=day,
            reason=why,
            notes=text,
            created_by=user,
            request_key=key,
        )
        for item, quantity in sold:
            returned = SaleReturnItem.objects.create(
                sale_return=record, sale_item=item, quantity=quantity
            )
            # The birds are live stock again first, then held in quarantine,
            # so available stock never passes through a negative figure.
            post_bird_movement(
                item.batch_id, quantity, "RETURN", returned.pk, day, user
            )
            start_quarantine(
                item.batch_id,
                quantity,
                f"Returned: sale {sale.sale_number}",
                returned.pk,
                day,
                user,
            )
        log_event(
            user,
            CREATE,
            record,
            {
                "sale_id": sale.pk,
                "date": day.isoformat(),
                "reason": why,
                "notes": text,
                "items": [
                    {"sale_item_id": item.pk, "quantity": quantity}
                    for item, quantity in sold
                ],
            },
        )
        return record

    return run_once(SaleReturn, request_key, work)


def void_return(return_id: int, reason: str, user) -> SaleReturn:
    """
    Void a return recorded by mistake (§6.3): its birds leave stock and
    quarantine again, and returnable quantity is restored. Refused once any of
    them has been released or has died. Needs no request_key: a second void is
    already refused.

    Also refused while a POSTED sale adjustment is linked to the return: void
    the adjustment first.
    """
    authorize(user, "sales.void_return")
    return_id = _clean_id(return_id, "return_id")
    why = clean_reason(reason, "reason")
    with transaction.atomic():
        found = SaleReturn.objects.filter(pk=return_id).first()
        if found is None:
            raise NotFound("Sale return", return_id)
        # The Sale lock first, then read the return again: it may have been
        # voided while we waited.
        acquire_sale_lock(found.sale_id)
        record = SaleReturn.objects.select_for_update().get(pk=return_id)
        if record.status != SaleReturn.Status.POSTED:
            raise Conflict("already_voided", "This record is already voided.")
        # record_sale_adjustment takes the same Sale lock, so none can be
        # linked between this check and the void.
        if record.adjustments.filter(status=SaleAdjustment.Status.POSTED).exists():
            raise Conflict(
                "adjustment_linked",
                "Void the adjustment linked to this return first.",
            )
        lines = list(record.items.select_related("sale_item").order_by("pk"))
        for batch in sorted({line.sale_item.batch_id for line in lines}):
            acquire_batch_lock(batch)
        for line in lines:
            # Refuses (quarantine_touched) if any bird has left, which rolls
            # back the lines already done.
            void_quarantine(return_quarantine_start(line.pk), line.pk, user)
            post_bird_movement(
                line.sale_item.batch_id,
                -line.quantity,
                "RETURN_REVERSAL",
                line.pk,
                today(),
                user,
            )
        record.mark_voided(user=user, reason=why)
        log_event(
            user,
            VOID,
            record,
            {"status": {"from": "POSTED", "to": "VOIDED"}, "void_reason": why},
        )
    return record


def record_sale_adjustment(
    sale_id: int,
    amount: Decimal,
    reason: str,
    notes: str,
    user,
    sale_return_id: int | None = None,
    request_key=None,
) -> SaleAdjustment:
    """
    Lower what a customer owes (§6.3). No money moves and no birds move. It is
    dated today, and can never take the balance below zero.
    """
    authorize(user, "sales.record_adjustment")
    sale_id = _clean_id(sale_id, "sale_id")
    value = clean_money(amount, "amount")
    why = clean_choice(reason, SaleAdjustment.Reason.values, "reason")
    text = clean_text(
        notes,
        "notes",
        max_length=NOTES_MAX_LENGTH,
        required=True,
        min_length=REASON_MIN_LENGTH,
    )
    return_id = (
        None if sale_return_id is None else _clean_id(sale_return_id, "sale_return_id")
    )
    if why == SaleAdjustment.Reason.RETURNED_BIRDS and return_id is None:
        raise ValidationFailed(
            "return_required", "Choose the return this is for.", "sale_return_id"
        )
    key = clean_request_key(request_key)

    def work() -> SaleAdjustment:
        sale = Sale.objects.select_for_update().filter(pk=sale_id).first()
        if sale is None:
            raise NotFound("Sale", sale_id)
        if sale.status != Sale.Status.CONFIRMED:
            raise Conflict(
                "sale_not_confirmed", "Only a confirmed sale can be adjusted."
            )
        if return_id is not None:
            linked = SaleReturn.objects.filter(pk=return_id, sale_id=sale.pk).first()
            if linked is None:
                raise NotFound("Sale return", return_id)
            if linked.status != SaleReturn.Status.POSTED:
                raise Conflict("return_voided", "That return has been voided.")
        owed = outstanding_balance(sale.pk)
        if value > owed:
            raise Conflict(
                "adjustment_exceeds_balance",
                f"The customer owes {owed:.2f} on this sale.",
            )
        record = SaleAdjustment.objects.create(
            sale=sale,
            amount=value,
            reason=why,
            sale_return_id=return_id,
            notes=text,
            date=today(),
            created_by=user,
            request_key=key,
        )
        log_event(
            user,
            CREATE,
            record,
            {
                "sale_id": sale.pk,
                "amount": f"{value:.2f}",
                "reason": why,
                "sale_return_id": return_id,
                "notes": text,
                "date": record.date.isoformat(),
            },
        )
        return record

    return run_once(SaleAdjustment, request_key, work)


def void_sale_adjustment(adjustment_id: int, reason: str, user) -> SaleAdjustment:
    """
    Void an adjustment recorded by mistake (§6.3). The amount is owed again.
    Needs no request_key: a second void is already refused.
    """
    authorize(user, "sales.void_adjustment")
    adjustment_id = _clean_id(adjustment_id, "adjustment_id")
    why = clean_reason(reason, "reason")
    with transaction.atomic():
        found = SaleAdjustment.objects.filter(pk=adjustment_id).first()
        if found is None:
            raise NotFound("Sale adjustment", adjustment_id)
        # The Sale lock first, then read the row again: it may have been voided
        # while we waited.
        sale = acquire_sale_lock(found.sale_id)
        record = SaleAdjustment.objects.select_for_update().get(pk=adjustment_id)
        if record.status != SaleAdjustment.Status.POSTED:
            raise Conflict("already_voided", "This record is already voided.")
        if sale.status != Sale.Status.CONFIRMED:
            raise Conflict(
                "sale_not_confirmed",
                "Only adjustments on a confirmed sale can be voided.",
            )
        record.mark_voided(user=user, reason=why)
        log_event(
            user,
            VOID,
            record,
            {"status": {"from": "POSTED", "to": "VOIDED"}, "void_reason": why},
        )
    return record


def acquire_sale_lock(sale_id: int) -> SaleInfo:
    """
    Lock the Sale row until the caller's transaction ends, so no other request
    can change the sale's payments, refunds or status between a check and a
    write (§2.1, principle 7). Internal: no permission check. Used by the
    money services of finance, after the period lock and before any account
    lock.
    """
    require_transaction()
    sale = Sale.objects.select_for_update().filter(pk=sale_id).first()
    if sale is None:
        raise NotFound("Sale", sale_id)
    return SaleInfo(
        id=sale.pk, customer_id=sale.customer_id, status=sale.status, date=sale.date
    )


def record_opening_balance(
    customer_id: int, amount: Decimal, notes: str, user, request_key=None
) -> CustomerOpeningBalance:
    """
    Record what a customer already owed on the day of the move from Excel
    (§6.3). No money and no birds move, no sale exists, and it is never
    revenue. It is dated today. A customer has at most one POSTED opening
    balance.
    """
    authorize(user, "sales.record_opening_balance")
    customer = _clean_id(customer_id, "customer_id")
    value = clean_money(amount, "amount")
    text = clean_text(
        notes,
        "notes",
        max_length=NOTES_MAX_LENGTH,
        required=True,
        min_length=REASON_MIN_LENGTH,
    )
    key = clean_request_key(request_key)

    def work() -> CustomerOpeningBalance:
        _require_customer(customer)
        _require_no_posted_opening_balance(customer)
        try:
            # A nested block, so the check below can still query after a
            # failed insert.
            with transaction.atomic():
                record = CustomerOpeningBalance.objects.create(
                    customer_id=customer,
                    amount=value,
                    date=today(),
                    notes=text,
                    created_by=user,
                    request_key=key,
                )
        except IntegrityError:
            # Another request saved this customer's balance a moment ago.
            _require_no_posted_opening_balance(customer)
            raise
        log_event(
            user,
            CREATE,
            record,
            {
                "customer_id": customer,
                "amount": f"{value:.2f}",
                "notes": text,
                "date": record.date.isoformat(),
            },
        )
        return record

    return run_once(CustomerOpeningBalance, request_key, work)


def void_opening_balance(
    opening_balance_id: int, reason: str, user
) -> CustomerOpeningBalance:
    """
    Void an opening balance recorded by mistake (§6.3). Refused while any
    POSTED payment points at it: void those first. Needs no request_key: a
    second void is already refused.
    """
    authorize(user, "sales.void_opening_balance")
    balance_id = _clean_id(opening_balance_id, "opening_balance_id")
    why = clean_reason(reason, "reason")
    with transaction.atomic():
        record = (
            CustomerOpeningBalance.objects.select_for_update()
            .filter(pk=balance_id)
            .first()
        )
        if record is None:
            raise NotFound("Opening balance", balance_id)
        if record.status != CustomerOpeningBalance.Status.POSTED:
            raise Conflict("already_voided", "This record is already voided.")
        # A payment on it locks this same row first (record_opening_balance_
        # payment), so none can slip in between this check and the write.
        if opening_balance_paid(record.pk) > 0:
            raise Conflict(
                "opening_balance_has_payments",
                "Money has been paid toward this opening balance. "
                "Void those payments first.",
            )
        record.mark_voided(user=user, reason=why)
        log_event(
            user,
            VOID,
            record,
            {"status": {"from": "POSTED", "to": "VOIDED"}, "void_reason": why},
        )
    return record


def acquire_opening_balance_lock(opening_balance_id: int) -> OpeningBalanceInfo:
    """
    Lock the opening balance row until the caller's transaction ends, so no
    other request can pay toward it, void a payment on it, or void it between
    a check and a write (§2.1, principle 7). Internal: no permission check.
    Used by the money services of finance, after the period lock (if they take
    one) and before any account lock.
    """
    require_transaction()
    record = (
        CustomerOpeningBalance.objects.select_for_update()
        .filter(pk=opening_balance_id)
        .first()
    )
    if record is None:
        raise NotFound("Opening balance", opening_balance_id)
    return OpeningBalanceInfo(
        id=record.pk,
        customer_id=record.customer_id,
        status=record.status,
        date=record.date,
    )


def _require_no_posted_opening_balance(customer_id: int) -> None:
    exists = CustomerOpeningBalance.objects.filter(
        customer_id=customer_id, status=CustomerOpeningBalance.Status.POSTED
    ).exists()
    if exists:
        raise Conflict(
            "opening_balance_exists",
            "This customer already has an opening balance. "
            "Void it first to record a different amount.",
        )


def _require_batch(batch_id: int):
    batch = get_batch(batch_id)
    if batch is None:
        raise NotFound("Batch", batch_id)
    return batch


def _lock_draft(sale_id: int) -> Sale:
    """Lock the Sale row (§2.1, principle 7) and check that it is a draft."""
    sale = Sale.objects.select_for_update().filter(pk=sale_id).first()
    if sale is None:
        raise NotFound("Sale", sale_id)
    if sale.status != Sale.Status.DRAFT:
        raise Conflict("not_a_draft", "Only a draft sale can be changed.")
    return sale


def _get_item(sale_id: int, item_id: int) -> SaleItem:
    item = SaleItem.objects.filter(pk=item_id, sale_id=sale_id).first()
    if item is None:
        raise NotFound("Sale item", item_id)
    return item


def _require_stock(sale_id: int, batch_id: int, extra: int) -> None:
    """The sale's lines for the batch plus `extra` birds must be available."""
    available = available_quantity(batch_id)
    wanted = quantity_on_sale(sale_id, batch_id) + extra
    if wanted > available:
        raise Conflict(
            "insufficient_stock",
            f"This batch has {available} birds available. "
            f"This sale would ask for {wanted}.",
        )


def _require_discount_fits(sale: Sale, new_subtotal: Decimal) -> None:
    if sale.discount > new_subtotal:
        raise Conflict(
            "discount_would_exceed_subtotal",
            "The discount would be more than the subtotal.",
        )


def _clean_draft_changes(changes: DraftSaleChanges) -> dict[str, object]:
    cleaned: dict[str, object] = {}
    for name, value in changes.items():
        if name not in _DRAFT_CHANGEABLE:
            raise ValidationFailed("unknown_field", "This cannot be changed.", name)
        if name == "customer_id":
            cleaned[name] = _clean_id(value, name)
        elif name == "channel":
            cleaned[name] = clean_choice(value, Sale.Channel.values, name)
        else:
            cleaned[name] = clean_money(value, name, allow_zero=True)
    return cleaned


def _clean_item_changes(changes: SaleItemChanges) -> dict[str, object]:
    cleaned: dict[str, object] = {}
    for name, value in changes.items():
        if name not in _ITEM_CHANGEABLE:
            raise ValidationFailed("unknown_field", "This cannot be changed.", name)
        if name == "quantity":
            cleaned[name] = clean_quantity(value, name)
        else:
            cleaned[name] = clean_money(value, name, allow_zero=True)
    return cleaned


def _clean_return_lines(items: list[ReturnLine]) -> list[ReturnLine]:
    if not isinstance(items, (list, tuple)):
        raise ValidationFailed("invalid_type", "Give a list of lines.", "items")
    if not items:
        raise ValidationFailed("no_items", "A return needs at least one line.", "items")
    lines = []
    for line in items:
        if not isinstance(line, ReturnLine):
            raise ValidationFailed("invalid_type", "Give a list of lines.", "items")
        lines.append(
            ReturnLine(
                sale_item_id=_clean_id(line.sale_item_id, "sale_item_id"),
                quantity=clean_quantity(line.quantity, "quantity"),
            )
        )
    # Two lines for one item could each pass alone and together return more
    # than was sold.
    if len({line.sale_item_id for line in lines}) != len(lines):
        raise ValidationFailed(
            "duplicate_item", "List each sale line only once.", "items"
        )
    return lines


def _clean_id(value: int, field: str) -> int:
    # bool is a subclass of int, and must not pass as an id.
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationFailed("invalid_type", "Enter a whole number.", field)
    return value


def _require_customer(customer_id: int) -> None:
    if not customer_exists(customer_id):
        raise NotFound("Customer", customer_id)
