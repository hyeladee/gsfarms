"""Customer services (architecture doc §4.3)."""

from functools import partial

from django.db import IntegrityError, transaction

from audit.changes import field_changes
from audit.models import AuditLog
from audit.services import log_event
from common.errors import Conflict, NotFound, ValidationFailed
from common.validators import (
    NAME_MAX_LENGTH,
    NOTES_MAX_LENGTH,
    clean_email,
    clean_phone,
    clean_text,
)
from crm.models import Customer
from crm.shapes import CustomerChanges, CustomerData
from users.services import authorize

_CLEANERS = {
    "name": partial(clean_text, field="name", max_length=NAME_MAX_LENGTH, required=True),
    # "" from these two means "none", which is stored as NULL.
    "phone": lambda value: clean_phone(value) or None,
    "email": lambda value: clean_email(value) or None,
    "address": partial(clean_text, field="address", max_length=NOTES_MAX_LENGTH),
    "notes": partial(clean_text, field="notes", max_length=NOTES_MAX_LENGTH),
}
# The only keys that may be sent as None.
_CLEARABLE = {"phone", "email"}


def create_customer(data: CustomerData, user) -> Customer:
    authorize(user, "crm.add_customer")
    with transaction.atomic():
        fields = {name: clean(getattr(data, name)) for name, clean in _CLEANERS.items()}
        _require_free(fields)
        try:
            # A nested block, so the duplicate check below can still query.
            with transaction.atomic():
                customer = Customer.objects.create(**fields)
        except IntegrityError:
            # Another request saved the same phone or email a moment ago.
            _require_free(fields)
            raise
        log_event(user, AuditLog.Action.CREATE, customer, fields)
    return customer


def update_customer(customer_id: int, changes: CustomerChanges, user) -> Customer:
    """A key left out is not changed. A phone or email sent as None is cleared."""
    authorize(user, "crm.change_customer")
    with transaction.atomic():
        customer = Customer.objects.select_for_update().filter(pk=customer_id).first()
        if customer is None:
            raise NotFound("Customer", customer_id)
        cleaned = _clean_changes(changes)
        before = {name: getattr(customer, name) for name in cleaned}
        changed = {
            name: value for name, value in cleaned.items() if before[name] != value
        }
        if not changed:
            raise ValidationFailed("nothing_to_change", "Nothing was changed.")
        _require_free(changed, exclude_pk=customer.pk)
        for name, value in changed.items():
            setattr(customer, name, value)
        try:
            with transaction.atomic():
                # auto_now is saved only when updated_at is listed.
                customer.save(update_fields=[*changed, "updated_at"])
        except IntegrityError:
            _require_free(changed, exclude_pk=customer.pk)
            raise
        log_event(
            user, AuditLog.Action.UPDATE, customer, field_changes(before, changed)
        )
    return customer


def _clean_changes(changes: CustomerChanges) -> dict[str, str | None]:
    cleaned = {}
    for name, value in changes.items():
        if name not in _CLEANERS:
            raise ValidationFailed("unknown_field", "This cannot be changed.", name)
        if value is None and name not in _CLEARABLE:
            raise ValidationFailed("required", "This field is required.", name)
        cleaned[name] = _CLEANERS[name](value)
    return cleaned


def _require_free(
    fields: dict[str, str | None], exclude_pk: int | None = None
) -> None:
    """Refuse a phone or email another customer has, and say whose it is."""
    others = Customer.objects.exclude(pk=exclude_pk)
    for field, lookup, code, label in (
        ("phone", "phone", "phone_taken", "phone number"),
        ("email", "email__iexact", "email_taken", "email"),
    ):
        value = fields.get(field)
        if value is None:
            continue
        other = others.filter(**{lookup: value}).first()
        if other is not None:
            raise Conflict(
                code, f"That {label} belongs to {other.name} (customer {other.pk})."
            )
