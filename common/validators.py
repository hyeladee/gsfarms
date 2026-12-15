"""
Limits on values and text (architecture doc §2.4.1).

Every service calls these before it writes. Each function returns the cleaned
value, or raises ValidationFailed naming the field.
"""

import re
from collections.abc import Collection
from decimal import Decimal

from django.contrib.auth.base_user import BaseUserManager
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from common.errors import ValidationFailed

MAX_QTY = 1_000_000

# Every money column is max_digits=14, decimal_places=2.
MONEY_MAX_DIGITS = 14
MONEY_DECIMAL_PLACES = 2
MAX_MONEY = Decimal("999999999999.99")
CENT = Decimal("0.01")

REASON_MIN_LENGTH = 3

NAME_MAX_LENGTH = 120
CODE_MAX_LENGTH = 40  # sku, batch code, sale_number
PHONE_MAX_LENGTH = 20
EMAIL_MAX_LENGTH = 254
REASON_MAX_LENGTH = 500  # reasons and mortality cause
NOTES_MAX_LENGTH = 2000  # notes and address

# A leading 0 means a local number in this country (Nigeria).
COUNTRY_CODE = "234"
# Room for the spaces and brackets people type, before they are removed.
PHONE_INPUT_MAX_LENGTH = 40


def clean_money(value: Decimal | int, field: str, *, allow_zero: bool = False) -> Decimal:
    """
    An amount of money. Must be above 0, or 0 and above with allow_zero=True.

    Floats are refused: they cannot hold most decimal amounts exactly. More
    than 2 decimal places is refused, never rounded.
    """
    # bool is a subclass of int, so True would otherwise count as 1.
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise ValidationFailed("invalid_type", "Enter an amount.", field)
    amount = Decimal(value)
    if not amount.is_finite():
        raise ValidationFailed("invalid_type", "Enter an amount.", field)
    if amount.as_tuple().exponent < -MONEY_DECIMAL_PLACES:
        raise ValidationFailed(
            "too_many_decimals", "Use at most 2 decimal places.", field
        )
    if amount < 0:
        raise ValidationFailed("negative", "The amount cannot be negative.", field)
    if amount == 0 and not allow_zero:
        raise ValidationFailed("not_positive", "The amount must be above 0.", field)
    if amount > MAX_MONEY:
        raise ValidationFailed("too_large", "The amount is too large.", field)
    # abs() turns Decimal("-0") into a plain 0.
    return abs(amount).quantize(CENT)


def _require_whole_number(value: int, field: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationFailed("invalid_type", "Enter a whole number.", field)


def clean_quantity(value: int, field: str = "quantity") -> int:
    """A number of birds for one entry: 1 to MAX_QTY."""
    _require_whole_number(value, field)
    if not 1 <= value <= MAX_QTY:
        raise ValidationFailed(
            "out_of_range", f"The quantity must be from 1 to {MAX_QTY:,}.", field
        )
    return value


def clean_signed_quantity(value: int, field: str = "quantity") -> int:
    """For stock adjustments: not 0, and at most MAX_QTY either way."""
    _require_whole_number(value, field)
    if value == 0 or abs(value) > MAX_QTY:
        raise ValidationFailed(
            "out_of_range",
            f"The quantity cannot be 0 or more than {MAX_QTY:,} either way.",
            field,
        )
    return value


def clean_text(
    value: str | None,
    field: str,
    *,
    max_length: int,
    required: bool = False,
    min_length: int = 0,
) -> str:
    """
    Trim text, then check it. A missing optional value comes back as "".

    min_length applies only when some text was given or the text is required.
    """
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValidationFailed("invalid_type", "Enter text.", field)
    text = value.strip()
    if not text:
        if required:
            raise ValidationFailed("required", "This field is required.", field)
        return ""
    # PostgreSQL text cannot store the NUL character.
    if "\x00" in text:
        raise ValidationFailed("invalid_character", "The text is not valid.", field)
    if len(text) < min_length:
        raise ValidationFailed(
            "too_short", f"Use at least {min_length} characters.", field
        )
    if len(text) > max_length:
        raise ValidationFailed(
            "too_long", f"Use at most {max_length} characters.", field
        )
    return text


def clean_reason(value: str | None, field: str = "reason") -> str:
    """reason, void_reason and cancel_reason: required, 3 to 500 characters."""
    return clean_text(
        value,
        field,
        max_length=REASON_MAX_LENGTH,
        required=True,
        min_length=REASON_MIN_LENGTH,
    )


def clean_choice(value: str, choices: Collection[str], field: str) -> str:
    """The value must be one of a fixed list (Django does not check on save)."""
    if not isinstance(value, str) or value not in choices:
        raise ValidationFailed("invalid_choice", "Choose a listed value.", field)
    return value


def clean_email(value: str | None, field: str = "email", *, required: bool = False) -> str:
    """A valid address with its domain in lower case, or "" if none was given."""
    text = clean_text(value, field, max_length=EMAIL_MAX_LENGTH, required=required)
    if not text:
        return ""
    email = BaseUserManager.normalize_email(text)
    try:
        validate_email(email)
    except ValidationError:
        raise ValidationFailed(
            "invalid_email", "Enter a valid email address.", field
        ) from None
    return email


def clean_phone(value: str | None, field: str = "phone", *, required: bool = False) -> str:
    """
    One saved form for a phone number, "+2348012345678", so the same number
    typed two ways cannot be saved twice. "" if none was given.
    """
    text = clean_text(value, field, max_length=PHONE_INPUT_MAX_LENGTH, required=required)
    if not text:
        return ""
    number = re.sub(r"[\s.()-]", "", text)
    if number.startswith("+"):
        digits = number[1:]
    elif number.startswith("00"):
        digits = number[2:]
    elif number.startswith("0"):
        digits = COUNTRY_CODE + number[1:]
    elif number.startswith(COUNTRY_CODE):
        digits = number
    else:
        raise ValidationFailed(
            "invalid_phone", "Start the number with 0 or + and the country code.", field
        )
    # "+234 (0)801..." carries the local 0 as well as the country code.
    if digits.startswith(COUNTRY_CODE):
        digits = COUNTRY_CODE + digits[len(COUNTRY_CODE) :].lstrip("0")
    # [0-9], not isdigit(), which also accepts digits of other scripts.
    # A country code never starts with 0.
    if not re.fullmatch(r"[1-9][0-9]{7,14}", digits):
        raise ValidationFailed("invalid_phone", "Enter a valid phone number.", field)
    return "+" + digits
