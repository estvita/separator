from django.apps import AppConfig


class BitrixConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "separator.bitrix"

    def ready(self):
        import separator.bitrix.calls  # noqa: F401  CRM route of call_dest b24
        import separator.bitrix.signals
