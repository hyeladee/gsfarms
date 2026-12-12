from django.db import models
from django.db.models.functions import Lower
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    """
    The project's user model (set as AUTH_USER_MODEL before the first migration).

    V1 adds no extra fields. The model exists so fields and constraints can be
    added later without rebuilding the user table and every table that points
    at it. Every other app refers to it through settings.AUTH_USER_MODEL (in
    models) or get_user_model() (in code), never by importing this class.
    """

    # AbstractUser allows a blank email. Here it is required.
    email = models.EmailField("email address", max_length=254)

    class Meta(AbstractUser.Meta):
        constraints = [
            # Unique ignoring upper/lower case, enforced by the database.
            models.UniqueConstraint(
                Lower("email"),
                name="users_user_email_ci_unique",
            ),
            # A required email can never be saved as an empty string.
            models.CheckConstraint(
                condition=~models.Q(email=""),
                name="users_user_email_not_blank",
            ),
        ]
