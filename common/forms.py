"""
Small form pieces every screen shares (architecture doc §1.2 and §2.4.6).

Forms only check the *shape* of what was typed (a number is a number, a date is
a date). Every business rule stays in the services (§1.1). Each create form
carries a hidden `request_key` so a double tap or a retry on a slow connection
cannot post the same thing twice.
"""

import uuid
from decimal import Decimal

from django import forms

from common.errors import ValidationFailed

MONEY_STEP = "0.01"


class MoneyField(forms.DecimalField):
    """An amount of money: two decimal places, more than zero."""

    def __init__(self, **kwargs):
        kwargs.setdefault("max_digits", 14)
        kwargs.setdefault("decimal_places", 2)
        kwargs.setdefault("min_value", Decimal(MONEY_STEP))
        kwargs.setdefault(
            "widget",
            forms.NumberInput(attrs={"step": MONEY_STEP, "inputmode": "decimal"}),
        )
        super().__init__(**kwargs)


class DateField(forms.DateField):
    """A date picked from the phone's own date picker. Blank means "today"."""

    def __init__(self, **kwargs):
        kwargs.setdefault("required", False)
        kwargs.setdefault("widget", forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
        kwargs.setdefault("input_formats", ["%Y-%m-%d"])
        super().__init__(**kwargs)


class ReasonField(forms.CharField):
    """Why something was voided, cancelled or corrected (the services check the length)."""

    def __init__(self, **kwargs):
        kwargs.setdefault("widget", forms.Textarea(attrs={"rows": 2}))
        super().__init__(**kwargs)


class RequestKeyForm(forms.Form):
    """
    A form for a service that creates a record. The key is made when the page
    opens. A failed submit shows the same form again with the same key, so
    pressing "Save" twice (or again after an error) still creates one record.
    """

    request_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid.uuid4)


def add_service_error(form: forms.Form, error: ValidationFailed) -> None:
    """Show a service's refusal under the field it names, or on top if there is none."""
    field = error.field if error.field in form.fields else None
    form.add_error(field, error.message)
