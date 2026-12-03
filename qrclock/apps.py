from django.apps import AppConfig


class QrclockConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "qrclock"
    verbose_name = "社員証QRコード打刻"

    def ready(self):
        from . import signals  # noqa: F401  利用停止に合わせて社員証を失効させる
