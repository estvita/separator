from django.apps import AppConfig


class TwentyConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "separator.twenty"
    verbose_name = "Twenty"

    def ready(self):
        import separator.twenty.phone  # noqa: F401  softphone operators and call signals
