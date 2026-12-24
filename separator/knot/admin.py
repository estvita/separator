from django.contrib import admin

from .models import Knot


class KnotInline(admin.StackedInline):
    model = Knot
    extra = 0
    max_num = 1
    can_delete = False
    fields = ("line", "amo_source", "twenty_account", "date_end", "broadcast_limit")
    autocomplete_fields = ("line", "amo_source", "twenty_account")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Knot)
class KnotAdmin(admin.ModelAdmin):
    list_display = ("id", "date_end", "broadcast_limit")
    search_fields = (
        "waba_phone__phone",
        "waba_phone__phone_id",
        "waweb_session__phone",
        "olx_user__olx_id",
        "telegram_bot__username",
        "line__name",
        "line__line_id",
        "line__portal__domain",
        "amo_source__name",
        "amo_source__installation__account__domain",
        "twenty_account__workspace_id",
    )
    fields = ("waba_phone", "waweb_session", "olx_user", "telegram_bot", "line", "amo_source", "twenty_account", "date_end", "broadcast_limit")
    autocomplete_fields = ("waba_phone", "waweb_session", "olx_user", "telegram_bot", "line", "amo_source", "twenty_account")
