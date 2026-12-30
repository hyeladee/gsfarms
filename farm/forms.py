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
from farm.shapes import (
    BATCH_STATUS_CHOICES,
    CAUSE_CATEGORY_CHOICES,
    NEW_BATCH_STATUS_CHOICES,
    BatchStatus,
    CauseCategory,
)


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
        label="Birds placed at the start",
        min_value=1,
        max_value=MAX_QTY,
        required=False,
        help_text="Optional. You can place birds later.",
    )
    expected_quantity = forms.IntegerField(
        label="Birds expected",
        min_value=1,
        max_value=MAX_QTY,
        required=False,
        help_text="Optional. A planning note only.",
    )
    start_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
    status = forms.ChoiceField(
        choices=NEW_BATCH_STATUS_CHOICES,
        initial=BatchStatus.ACTIVE,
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


class BatchEditForm(forms.Form):
    """Edit a batch. Birds and status have their own forms."""

    product = forms.TypedChoiceField(coerce=int, choices=())
    code = forms.CharField(max_length=CODE_MAX_LENGTH)
    start_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
    expected_quantity = forms.IntegerField(
        label="Birds expected",
        min_value=1,
        max_value=MAX_QTY,
        required=False,
        help_text="Optional. A planning note only.",
    )
    notes = forms.CharField(
        max_length=NOTES_MAX_LENGTH, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )

    def __init__(self, *args, product_choices=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].choices = [(p.id, p.name) for p in product_choices]


class PlaceBirdsForm(RequestKeyForm):
    quantity = forms.IntegerField(label="Birds placed", min_value=1, max_value=MAX_QTY)
    date = DateField()
    notes = forms.CharField(
        max_length=NOTES_MAX_LENGTH, required=False, help_text="Optional, for example the hatchery."
    )


class BatchStatusForm(forms.Form):
    """Every status but the current one. The service decides which changes are legal."""

    new_status = forms.ChoiceField(choices=(), label="New status")

    def __init__(self, *args, current="", **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["new_status"].choices = [
            (value, label) for value, label in BATCH_STATUS_CHOICES if value != current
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


class MortalityForm(RequestKeyForm):
    quantity = forms.IntegerField(label="Birds that died", min_value=1, max_value=MAX_QTY)
    date = DateField()
    cause_category = forms.ChoiceField(
        label="Cause", choices=CAUSE_CATEGORY_CHOICES, initial=CauseCategory.UNKNOWN
    )
    cause = forms.CharField(
        label="Details", max_length=REASON_MAX_LENGTH, required=False, help_text="Optional."
    )
    from_quarantine = forms.TypedChoiceField(
        label="Were they in quarantine?",
        coerce=int,
        required=False,
        empty_value=None,
        help_text="Pick the incident if the dead birds were in quarantine.",
    )

    def __init__(self, *args, open_incidents=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["from_quarantine"].choices = [("", "No, they were on sale stock")] + [
            (i.id, f"{i.date:%d %b %Y}: {i.reason} ({i.remaining} left)") for i in open_incidents
        ]


class QuarantineForm(RequestKeyForm):
    quantity = forms.IntegerField(label="Birds to quarantine", min_value=1, max_value=MAX_QTY)
    reason = ReasonField(max_length=REASON_MAX_LENGTH)
    date = DateField()


class ReleaseForm(RequestKeyForm):
    quantity = forms.IntegerField(label="Birds to release", min_value=1, max_value=MAX_QTY)
    date = DateField()

    def __init__(self, *args, incident, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["quantity"].help_text = (
            f"{incident.remaining} of the {incident.quantity} birds from "
            f"{incident.date:%d %b %Y} are still in quarantine."
        )


class VoidForm(forms.Form):
    """The reason typed beside a Void button."""

    reason = ReasonField(max_length=REASON_MAX_LENGTH)
