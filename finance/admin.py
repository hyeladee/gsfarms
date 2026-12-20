from django.contrib import admin

from common.admin import ReadOnlyAdmin
from finance.models import FinancialAccount, PeriodLock


@admin.register(FinancialAccount)
class FinancialAccountAdmin(ReadOnlyAdmin):
    list_display = ("name", "type", "opening_balance", "opening_date", "is_active")
    list_filter = ("type", "is_active")


@admin.register(PeriodLock)
class PeriodLockAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "locked_until", "reason", "created_by")
    list_select_related = ("created_by",)
