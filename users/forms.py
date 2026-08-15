from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User
from django import forms


class UserCreationForm(UserCreationForm):
    first_name = forms.CharField(max_length=50, required=True)
    last_name = forms.CharField(max_length=50, required=True)
    email = forms.EmailField(required=True)

    field_order = ["first_name", "last_name", "email", "username"]

    class Meta(UserCreationForm.Meta):
        model = User
        fields = UserCreationForm.Meta.fields + ("first_name", "last_name", "email")

    def clean_email(self):
        """
        Validates that the submitted email address is completely unique
        across the active database.
        """
        # Extract the sanitized email string from the cleaned data dictionary
        email = self.cleaned_data.get("email")

        # Query the database to check if any other user has this email address
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("A user with this email address already exists.")

        return email
