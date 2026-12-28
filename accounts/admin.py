from django.contrib import admin

from accounts.models import ApiToken


@admin.register(ApiToken)
class ApiTokenAdmin(admin.ModelAdmin):
    """Fully read-only: tokens are created and revoked through the app (docs/PLAN.md 1)."""

    list_display = (
        "name",
        "user",
        "prefix",
        "read_only",
        "created_at",
        "last_used_at",
        "expires_at",
        "revoked_at",
    )
    exclude = ("key_hash",)

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in ApiToken._meta.fields if f.name != "key_hash"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        # Only as the cascade of deleting its user (docs/PLAN.md 2.2); the admin asks
        # this for every cascaded row and refuses the user otherwise.
        match = request.resolver_match
        return match is not None and match.url_name.startswith("auth_user_")
