from django.apps import AppConfig


class KnotConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "separator.knot"

    def ready(self):
        import separator.knot.signals  # noqa: F401
