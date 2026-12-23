from django.apps import AppConfig


class IdcardsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "idcards"
    verbose_name = "デジタル社員証"

    def ready(self):
        from . import signals  # noqa: F401
