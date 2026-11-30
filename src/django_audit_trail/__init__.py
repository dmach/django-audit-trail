"""Public API for django_audit_trail.

Model classes are exported lazily through ``__getattr__``
because importing them before the app registry is ready fails.
"""

from .context import audit_trail_event
from .exceptions import AuditTrailActionForbidden, AuditTrailError

__all__ = [
    "AuditTrailActionForbidden",
    "AuditTrailError",
    "AuditedModel",
    "Event",
    "audit_trail_event",
]


def __getattr__(name):
    # Imported lazily: at package-import time the app registry is not ready.

    if name == "Event":
        from .models import Event

        return Event

    if name == "AuditedModel":
        from .models import AuditedModel

        return AuditedModel

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
