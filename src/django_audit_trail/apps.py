"""App configuration for django_audit_trail.

Registers the system checks and installs audited M2M descriptor hooks on startup.
"""

from django.apps import AppConfig, apps


class DjangoAuditTrailConfig(AppConfig):
    name = "django_audit_trail"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from . import checks  # noqa: F401 - registers the system checks

        self._configure_m2m_descriptors()

    def _configure_m2m_descriptors(self):
        """Retry descriptor installation for relations resolved after class_prepared."""
        from .models import _install_audited_m2m_descriptor

        for model in apps.get_models():
            _install_audited_m2m_descriptor(model)
