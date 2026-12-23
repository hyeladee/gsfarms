from django.contrib import admin

from common.admin import ReadOnlyAdmin
from finance.models import (
    Expense,
    FinancialAccount,
    FinancialTransaction,
    Payment,
    PeriodLock,
    Transfer,
)


@admin.register(FinancialAccount)
class FinancialAccountAdmin(ReadOnlyAdmin):
    list_display = ("name", "type", "opening_balance", "opening_date", "is_active")
    list_filter = ("type", "is_active")


@admin.register(PeriodLock)
class PeriodLockAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "locked_until", "reason", "created_by")
    list_select_related = ("created_by",)


@admin.register(FinancialTransaction)
class FinancialTransactionAdmin(ReadOnlyAdmin):
    list_display = ("id", "date", "account", "direction", "amount", "type", "reverses")
    list_filter = ("type", "direction")
    list_select_related = ("account",)


@admin.register(Payment)
class PaymentAdmin(ReadOnlyAdmin):
    list_display = ("id", "sale", "type", "amount", "method", "status", "received_by")
    list_filter = ("type", "status", "method")
    list_select_related = ("sale", "received_by")


@admin.register(Expense)
class ExpenseAdmin(ReadOnlyAdmin):
    list_display = ("id", "category", "batch", "status", "financial_transaction")
    list_filter = ("category", "status")
    list_select_related = ("financial_transaction", "batch")


@admin.register(Transfer)
class TransferAdmin(ReadOnlyAdmin):
    list_display = ("id", "source_transaction", "destination_transaction", "status")
    list_filter = ("status",)
    list_select_related = ("source_transaction", "destination_transaction")
