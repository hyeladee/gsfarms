from django.contrib import admin


class ReadOnlyAdmin(admin.ModelAdmin):
    """Django admin shows business data and never changes it (§2.4.5)."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
