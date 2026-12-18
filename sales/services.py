"""Sale services (architecture doc §6.3)."""

from django.db import IntegrityError, transaction

from audit.services import CREATE, UPDATE, field_changes, log_event
from common.errors import Conflict, NotFound, ValidationFailed
from common.request_keys import clean_request_key, run_once
from common.validators import clean_choice, clean_money
from crm.selectors import customer_exists
from sales.models import Sale
from sales.selectors import subtotal
from sales.shapes import DraftSaleChanges
from users.services import authorize

# The only keys update_draft_sale accepts (DraftSaleChanges, §1.3.3).
_CHANGEABLE = {"customer_id", "channel", "discount"}


def create_draft_sale(
    customer_id: int, channel: str, user, request_key=None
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
        sale = Sale.objects.select_for_update().filter(pk=sale_id).first()
        if sale is None:
            raise NotFound("Sale", sale_id)
        if sale.status != Sale.Status.DRAFT:
            raise Conflict("not_a_draft", "Only a draft sale can be changed.")
        cleaned = _clean_changes(changes)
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


def _clean_changes(changes: DraftSaleChanges) -> dict[str, object]:
    cleaned: dict[str, object] = {}
    for name, value in changes.items():
        if name not in _CHANGEABLE:
            raise ValidationFailed("unknown_field", "This cannot be changed.", name)
        if name == "customer_id":
            cleaned[name] = _clean_id(value, name)
        elif name == "channel":
            cleaned[name] = clean_choice(value, Sale.Channel.values, name)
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
