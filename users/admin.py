from django.contrib import admin
from django.contrib.auth import get_user_model

from common.admin import ReadOnlyAdmin


@admin.register(get_user_model())
class UserAdmin(ReadOnlyAdmin):
    list_display = ("username", "email", "is_active")
    search_fields = ("username", "email")
