from django.contrib import admin

from common.admin import ReadOnlyAdmin
from sales.models import Sale, SaleItem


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
