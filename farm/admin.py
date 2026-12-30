from django.contrib import admin

from common.admin import ReadOnlyAdmin
from farm.models import Batch, BirdMovement, MortalityRecord, Product, QuarantineEvent


@admin.register(Product)
class ProductAdmin(ReadOnlyAdmin):
    list_display = ("name", "sku", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "sku")


@admin.register(Batch)
class BatchAdmin(ReadOnlyAdmin):
    list_display = ("code", "product", "start_date", "expected_quantity", "status")
    list_filter = ("status",)
    list_select_related = ("product",)
    search_fields = ("code",)


@admin.register(BirdMovement)
class BirdMovementAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "batch", "type", "quantity", "date", "created_by")
    list_filter = ("type",)
    list_select_related = ("batch", "created_by")


@admin.register(MortalityRecord)
class MortalityRecordAdmin(ReadOnlyAdmin):
    list_display = ("date", "batch", "quantity", "cause_category", "status", "created_by")
    list_filter = ("status", "cause_category")
    list_select_related = ("batch", "created_by")


@admin.register(QuarantineEvent)
class QuarantineEventAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "batch", "type", "quantity", "date", "created_by")
    list_filter = ("type",)
    list_select_related = ("batch", "created_by")
