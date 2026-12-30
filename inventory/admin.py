"""Read-only admin: any admin write would bypass the stock invariants and the audit log (PLAN 2.1)."""

from django.contrib import admin

from .models import (
    AttributeDefinition,
    Category,
    Checkout,
    KitItem,
    Location,
    MaintenanceLog,
    MaintenanceTask,
    PartPhoto,
    PartType,
    StockItem,
    TaskSupply,
)


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def has_view_permission(self, request, obj=None) -> bool:
        return request.user.is_active and request.user.is_staff


for model in (
    Category,
    AttributeDefinition,
    PartType,
    PartPhoto,
    Location,
    StockItem,
    MaintenanceTask,
    TaskSupply,
    MaintenanceLog,
    Checkout,
    KitItem,
):
    admin.site.register(model, ReadOnlyAdmin)
