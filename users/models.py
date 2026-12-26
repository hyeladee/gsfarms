from django.db import models
from django.db.models.functions import Lower
from django.contrib.auth.models import AbstractUser, Group, UserManager


class LowerCaseUserManager(UserManager):
    def get_by_natural_key(self, username):
        # Every sign-in looks the user up here, so "Dave" and "dave" are the
        # same person on the login page and on the admin login page.
        return super().get_by_natural_key(username.lower())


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

    objects = LowerCaseUserManager()

    @classmethod
    def normalize_username(cls, username):
        # Django calls this from create_user and createsuperuser.
        username = super().normalize_username(username)
        return username.lower() if isinstance(username, str) else username

    class Meta(AbstractUser.Meta):
        permissions = [
            (
                "manage_users",
                "Can invite, correct, deactivate users and assign roles",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                Lower("username"),
                name="users_user_username_ci_unique",
            ),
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


class Role(Group):
    """
    A role is a Django Group (users/roles.py). This proxy adds no table and no
    column: it only lets the admin site list the roles under "Users" instead of
    under "Authentication and Authorization". No other code uses it; services,
    `setup_roles` and permission checks keep working with `Group`.
    """

    class Meta:
        proxy = True
        verbose_name = "role"
        verbose_name_plural = "roles"
