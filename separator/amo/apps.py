from django.apps import AppConfig


class AmoConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "separator.amo"
    verbose_name = "amoCRM"

    def ready(self):
        import separator.amo.calls  # noqa: F401  softphone operators, CRM route and call signals
        import separator.amo.signals  # noqa: F401
