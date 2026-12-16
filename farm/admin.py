from django.contrib import admin

from common.admin import ReadOnlyAdmin
from farm.models import Product


@admin.register(Product)
class ProductAdmin(ReadOnlyAdmin):
    list_display = ("name", "sku", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "sku")
