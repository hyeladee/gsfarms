"""
Forms of the farm screens. They only check the shape of what was typed;
every business rule (a free code, a legal status change) is the service's (§1.1).
Products and batches need no `request_key`: a repeated name or code is already
refused (§2.4.6). A stock correction does need one.
"""

from django import forms

from common.dates import today
from common.forms import DateField, ReasonField, RequestKeyForm
from common.validators import (
    CODE_MAX_LENGTH,
    MAX_QTY,
    NAME_MAX_LENGTH,
    NOTES_MAX_LENGTH,
    REASON_MAX_LENGTH,
)
from farm.models import Batch


class ProductForm(forms.Form):
    name = forms.CharField(max_length=NAME_MAX_LENGTH)
    sku = forms.CharField(
        max_length=CODE_MAX_LENGTH, required=False, help_text="Your own short code. Optional."
    )


class ProductEditForm(ProductForm):
    is_active = forms.BooleanField(
        required=False, help_text="Untick to stop using this product for new batches."
    )


class BatchForm(forms.Form):
    product = forms.TypedChoiceField(coerce=int, choices=())
    code = forms.CharField(max_length=CODE_MAX_LENGTH)
    initial_qty = forms.IntegerField(
        label="Birds at the start", min_value=1, max_value=MAX_QTY
    )
    start_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
    status = forms.ChoiceField(
        choices=[
            (Batch.Status.ACTIVE, "Active (already started)"),
            (Batch.Status.PLANNED, "Planned (starts later)"),
        ],
        initial=Batch.Status.ACTIVE,
    )
    notes = forms.CharField(
        max_length=NOTES_MAX_LENGTH, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )

    def __init__(self, *args, product_choices=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].choices = [("", "Choose a product")] + [
            (p.id, p.name) for p in product_choices
        ]
        self.fields["start_date"].initial = today


class BatchStatusForm(forms.Form):
    """Every status but the current one. The service decides which changes are legal."""

    new_status = forms.ChoiceField(choices=(), label="New status")

    def __init__(self, *args, current="", **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["new_status"].choices = [
            (value, label) for value, label in Batch.Status.choices if value != current
        ]


class AdjustForm(RequestKeyForm):
    signed_qty = forms.IntegerField(
        label="Change in birds",
        min_value=-MAX_QTY,
        max_value=MAX_QTY,
        help_text="Use a minus sign to take birds away, for example -5.",
    )
    reason = ReasonField(max_length=REASON_MAX_LENGTH)
    date = DateField()

    def clean_signed_qty(self):
        value = self.cleaned_data["signed_qty"]
        if value == 0:
            raise forms.ValidationError("Enter a number other than zero.")
        return value
