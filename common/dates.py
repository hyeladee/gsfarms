"""
Business dates (architecture doc §2.4.2).

"Today" is always today in the business time zone (settings.TIME_ZONE,
Africa/Lagos). The user may date farm events (clean_farm_date) and money and
sales (clean_money_date). Voids, cancellations, adjustments and opening
balances are always today(). A financial account's opening date
(clean_opening_date) is not after today and has no backdate limit.
"""

from datetime import date, datetime, timedelta

from django.conf import settings
from django.utils import timezone

from common.errors import ValidationFailed


def today() -> date:
    # get_default_timezone() is settings.TIME_ZONE, even if a request has
    # activated another time zone for display.
    return timezone.localdate(timezone=timezone.get_default_timezone())


def _clean_past_date(value: date | None, field: str, days_back: int) -> date:
    """None means today. Not in the future, and at most days_back days ago."""
    current = today()
    if value is None:
        value = current
    # datetime is a subclass of date, and must not slip through.
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValidationFailed("invalid_type", "Enter a date.", field)
    if value > current:
        raise ValidationFailed("date_in_future", "The date is in the future.", field)
    if value < current - timedelta(days=days_back):
        raise ValidationFailed(
            "date_too_old", f"The date is more than {days_back} days ago.", field
        )
    return value


def _require_not_before(value: date, field: str, not_before: date | None) -> None:
    if not_before is not None and value < not_before:
        raise ValidationFailed(
            "date_too_early", f"The date cannot be before {not_before}.", field
        )


def clean_farm_date(
    value: date | None, field: str = "date", *, not_before: date | None = None
) -> date:
    """
    A date for a farm event, at most FARM_BACKDATE_DAYS ago.

    not_before is the batch start, quarantine start or sale date.
    """
    value = _clean_past_date(value, field, settings.FARM_BACKDATE_DAYS)
    _require_not_before(value, field, not_before)
    return value


def clean_money_date(
    value: date | None,
    field: str = "date",
    *,
    locked_until: date | None,
    not_before: date | None = None,
) -> date:
    """
    A date for money or a sale, at most MONEY_BACKDATE_DAYS ago.

    locked_until is the current lock date, or None when nothing is locked. It
    has no default, so a service cannot forget it. not_before is the latest of
    the dates that apply: account opening date, sale date, batch start date.
    """
    value = _clean_past_date(value, field, settings.MONEY_BACKDATE_DAYS)
    if locked_until is not None and value <= locked_until:
        raise ValidationFailed(
            "period_locked", f"Dates up to {locked_until} are locked.", field
        )
    _require_not_before(value, field, not_before)
    return value


def clean_opening_date(value: date | None, field: str = "opening_date") -> date:
    """
    The day a financial account's opening balance counts from (§7.1).

    None means today. Not in the future. There is no backdate limit and no lock
    date: an account is opened on the day its balance was true, which can be
    long ago (the move from Excel). Nothing can be dated before it.
    """
    current = today()
    if value is None:
        return current
    # datetime is a subclass of date, and must not slip through.
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValidationFailed("invalid_type", "Enter a date.", field)
    if value > current:
        raise ValidationFailed("date_in_future", "The date is in the future.", field)
    return value
