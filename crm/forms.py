"""
Forms of the customer screens. They only check the shape of what was typed;
every business rule (a valid phone, a free email) is the service's (§1.1).
A customer needs no `request_key`: a repeated phone or email is already
refused (§2.4.6).
"""

from django import forms

from common.validators import (
    EMAIL_MAX_LENGTH,
    NAME_MAX_LENGTH,
    NOTES_MAX_LENGTH,
    PHONE_INPUT_MAX_LENGTH,
)


class CustomerForm(forms.Form):
    name = forms.CharField(max_length=NAME_MAX_LENGTH)
    phone = forms.CharField(
        max_length=PHONE_INPUT_MAX_LENGTH,
        required=False,
        help_text="Any usual way of writing it, for example 0801 234 5678.",
        widget=forms.TextInput(attrs={"type": "tel", "inputmode": "tel"}),
    )
    email = forms.CharField(
        max_length=EMAIL_MAX_LENGTH,
        required=False,
        widget=forms.TextInput(attrs={"type": "email", "inputmode": "email"}),
    )
    address = forms.CharField(
        max_length=NOTES_MAX_LENGTH, required=False, widget=forms.Textarea(attrs={"rows": 2})
    )
    notes = forms.CharField(
        max_length=NOTES_MAX_LENGTH, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
