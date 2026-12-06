from django.apps import AppConfig


class QrcardsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "qrcards"
    verbose_name = "QR 社員証・QR 打刻"

    def ready(self):
        from . import signals  # noqa: F401
