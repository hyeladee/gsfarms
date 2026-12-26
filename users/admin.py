from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group

from common.admin import ReadOnlyAdmin
from users.models import Role


@admin.register(get_user_model())
class UserAdmin(ReadOnlyAdmin):
    list_display = ("username", "email", "is_active")
    search_fields = ("username", "email")


# Roles are Django groups. Their permissions are set by `setup_roles` and match
# the table in the architecture doc (§3.4.5), so they are shown here and never
# edited. Django registers its own editable Group admin under "Authentication
# and Authorization", so remove it and show the read-only `Role` proxy under
# "Users" instead.
if admin.site.is_registered(Group):
    admin.site.unregister(Group)


@admin.register(Role)
class RoleAdmin(ReadOnlyAdmin):
    list_display = ("name",)
    search_fields = ("name",)
