from django.contrib import admin

from common.admin import ReadOnlyAdmin
from finance.models import PeriodLock


@admin.register(PeriodLock)
class PeriodLockAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "locked_until", "reason", "created_by")
    list_select_related = ("created_by",)
