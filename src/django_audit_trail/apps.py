"""App configuration for django_audit_trail.

Registers the system checks on startup.
"""

from django.apps import AppConfig


class DjangoAuditTrailConfig(AppConfig):
    name = "django_audit_trail"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from . import checks  # noqa: F401 - registers the system checks
