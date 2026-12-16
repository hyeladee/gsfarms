"""Farm services (architecture doc §5.3)."""

import re
from functools import partial

from django.db import IntegrityError, transaction

from audit.services import CREATE, UPDATE, field_changes, log_event
from common.errors import Conflict, NotFound, ValidationFailed
from common.validators import CODE_MAX_LENGTH, NAME_MAX_LENGTH, clean_text
from farm.models import Product
from farm.shapes import ProductChanges
from users.services import authorize

_SKU_PATTERN = re.compile(r"[A-Za-z0-9_-]+")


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


def _clean_sku(value: str | None) -> str | None:
    """Letters, digits, hyphen and underscore, saved in capitals. None if blank."""
    text = clean_text(value, "sku", max_length=CODE_MAX_LENGTH)
    if not text:
        return None
    # Checked before upper(), which turns some other letters into ASCII ones.
    if not _SKU_PATTERN.fullmatch(text):
        raise ValidationFailed(
            "invalid_sku",
            "Use letters, digits, hyphen and underscore only, with no spaces.",
            "sku",
        )
    return text.upper()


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


def _require_free(
    fields: dict[str, object], exclude_pk: int | None = None
) -> None:
    """Refuse a sku another product has, and say whose it is."""
    sku = fields.get("sku")
    if sku is None:
        return
    other = Product.objects.exclude(pk=exclude_pk).filter(sku__iexact=sku).first()
    if other is not None:
        raise Conflict(
            "sku_taken", f"That SKU belongs to {other.name} (product {other.pk})."
        )
