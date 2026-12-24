from django.contrib import admin

from .models import TwentyAccount, TwentyCallRoute


@admin.register(TwentyAccount)
class TwentyAccountAdmin(admin.ModelAdmin):
    list_display = ("__str__", "instance_url", "owner", "active")
    search_fields = ("workspace_name", "workspace_id", "owner__username", "owner__email")
    autocomplete_fields = ("owner",)
    exclude = ("workspace_id", "workspace_name", "connection_token", "token_digest")

    def has_add_permission(self, request):
        return False


@admin.register(TwentyCallRoute)
class TwentyCallRouteAdmin(admin.ModelAdmin):
    list_display = ("phone", "account", "created_at")
    raw_id_fields = ("phone", "account")
