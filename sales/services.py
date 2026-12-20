"""Sale services (architecture doc §6.3)."""

import datetime
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from audit.services import CONFIRM, CREATE, DELETE, UPDATE, field_changes, log_event
from common.dates import clean_money_date
from common.errors import Conflict, NotFound, ValidationFailed
from common.request_keys import clean_request_key, run_once
from common.transactions import require_transaction
from common.validators import clean_choice, clean_money, clean_quantity
from crm.selectors import customer_exists
from farm.selectors import available_quantity, get_batch, get_product
from farm.services import acquire_batch_lock, post_bird_movement
from finance.services import acquire_period_lock
from sales.models import Sale, SaleItem
from sales.selectors import batch_ids, quantity_on_sale, subtotal, total
from sales.shapes import DraftSaleChanges, SaleInfo, SaleItemChanges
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


def _clean_id(value: int, field: str) -> int:
    # bool is a subclass of int, and must not pass as an id.
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationFailed("invalid_type", "Enter a whole number.", field)
    return value


def _require_customer(customer_id: int) -> None:
    if not customer_exists(customer_id):
        raise NotFound("Customer", customer_id)
