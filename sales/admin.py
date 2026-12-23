from django.contrib import admin

from common.admin import ReadOnlyAdmin
from sales.models import (
    CustomerOpeningBalance,
    Sale,
    SaleAdjustment,
    SaleItem,
    SaleReturn,
    SaleReturnItem,
)


@admin.register(Sale)
class SaleAdmin(ReadOnlyAdmin):
    list_display = ("sale_number", "customer", "status", "channel", "date", "discount")
    list_filter = ("status", "channel")
    list_select_related = ("customer",)
    search_fields = ("sale_number",)


@admin.register(SaleItem)
class SaleItemAdmin(ReadOnlyAdmin):
    list_display = ("sale", "product", "batch", "quantity", "unit_price")
    list_select_related = ("sale", "product", "batch")


@admin.register(SaleReturn)
class SaleReturnAdmin(ReadOnlyAdmin):
    list_display = ("pk", "sale", "date", "status", "reason")
    list_filter = ("status",)
    list_select_related = ("sale",)


@admin.register(SaleReturnItem)
class SaleReturnItemAdmin(ReadOnlyAdmin):
    list_display = ("sale_return", "sale_item", "quantity")
    list_select_related = ("sale_return", "sale_item")


@admin.register(SaleAdjustment)
class SaleAdjustmentAdmin(ReadOnlyAdmin):
    list_display = ("pk", "sale", "amount", "reason", "date", "status")
    list_filter = ("status", "reason")
    list_select_related = ("sale",)


@admin.register(CustomerOpeningBalance)
class CustomerOpeningBalanceAdmin(ReadOnlyAdmin):
    list_display = ("pk", "customer", "amount", "date", "status")
    list_filter = ("status",)
    list_select_related = ("customer",)
