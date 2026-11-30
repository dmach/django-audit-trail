"""Context managers and context variables for django_audit_trail.

The active event is a ``ContextVar`` so it isolates threads and asyncio tasks.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from django.db import transaction

from .exceptions import AuditTrailError

# ContextVar, not threading.local: isolates the active event across threads and asyncio tasks.
_active_event: ContextVar = ContextVar("django_audit_trail_event", default=None)


@contextmanager
def audit_trail_event(user=None, http_request_id=None, comment=None):
    """Run work inside one audit Event, wrapped in a transaction.

    The Event is created inside the transaction, so a rollback removes it.
    Events can nest: each level gets its own Event, and the outer one resumes
    after the inner block exits. ``comment`` is the free-text "why" recorded on
    the event.
    """
    # Validate metadata even before entering the transaction.

    if comment is not None and not isinstance(comment, str):
        raise AuditTrailError("comment must be a string or None.")

    if http_request_id is not None:
        if not isinstance(http_request_id, str):
            raise AuditTrailError("http_request_id must be a string or None.")
        if len(http_request_id) > 255:
            raise AuditTrailError("http_request_id must be at most 255 characters.")
        if any(ord(char) < 32 or ord(char) == 127 for char in http_request_id):
            raise AuditTrailError("http_request_id must not contain control characters.")

    # Imported lazily: this module is imported while the app registry is
    # still populating, where importing models eagerly would fail.
    from .models import Event

    with transaction.atomic():
        event = Event.objects.create(user=user, http_request_id=http_request_id, comment=comment)
        token = _active_event.set(event)
        try:
            yield event
        finally:
            _active_event.reset(token)


def get_audit_trail_event():
    event = _active_event.get()
    if event is None:
        raise AuditTrailError(
            "No active audit event context. Wrap your code in the 'audit_trail_event()' context manager."
        )
    return event
