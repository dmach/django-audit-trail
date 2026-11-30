"""Context managers and context variables for django_audit_trail.

The active event is a ``ContextVar`` so it isolates threads and asyncio tasks.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from .exceptions import AuditTrailError

# ContextVar, not threading.local: isolates the active event across threads and asyncio tasks.
_active_event: ContextVar = ContextVar("django_audit_trail_event", default=None)

# The point in time being viewed: an Event, _BEFORE_FIRST_EVENT, or None (the present).
_time_travel_event: ContextVar = ContextVar("django_audit_trail_time_travel", default=None)


class BeforeFirstEvent:
    """Sentinel for a valid travel point that holds no data: before the first event.

    Instances are singletons and survive copy, deepcopy and pickle so identity
    comparisons against the travel point remain valid.
    """

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __reduce__(self):
        return (type(self), ())

    def __repr__(self):
        return "<before first event>"


_BEFORE_FIRST_EVENT = BeforeFirstEvent()


@contextmanager
def audit_trail_event(user=None, http_request_id=None, comment=None):
    """Run work inside one audit Event, wrapped in a transaction.

    The Event is created inside the transaction, so a rollback removes it.
    Events can nest: each level gets its own Event, and the outer one resumes
    after the inner block exits. ``comment`` is the free-text "why" recorded on
    the event.
    """
    if _time_travel_event.get() is not None:
        raise AuditTrailError(
            "An audit event cannot be started while time travel is active. "
            "Exit the 'audit_trail_time_travel()' context first."
        )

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


@contextmanager
def audit_trail_time_travel(point):
    """Read-only view of the audited data at a past point in time.

    `point` is a saved Event instance or a timezone-aware datetime; the latter
    resolves to the latest event whose timestamp does not exceed it. The
    timeline order is the Event primary key and timestamps are advisory, so
    datetime resolution is approximate. Mutations are forbidden while the view
    is active. Nested views let the innermost win.
    """
    if _active_event.get() is not None:
        raise AuditTrailError(
            "Time travel cannot be entered while an audit event is active. "
            "Exit the 'audit_trail_event()' context first."
        )
    from .models import Event

    if isinstance(point, datetime):
        if timezone.is_naive(point):
            raise AuditTrailError("audit_trail_time_travel() requires a timezone-aware datetime, not a naive one.")
        event = Event.objects.filter(timestamp__lte=point).order_by("-pk").first()
        if event is None:
            event = _BEFORE_FIRST_EVENT
    elif isinstance(point, Event):
        if point.pk is None:
            raise AuditTrailError("audit_trail_time_travel() requires a saved Event instance (pk is None).")
        event = point
    else:
        raise AuditTrailError(
            "audit_trail_time_travel() requires an Event instance or a timezone-aware datetime; "
            f"got {type(point).__name__}."
        )
    token = _time_travel_event.set(event)
    try:
        yield
    finally:
        _time_travel_event.reset(token)


def get_audit_trail_event():
    event = _active_event.get()
    if event is None:
        raise AuditTrailError(
            "No active audit event context. Wrap your code in the 'audit_trail_event()' context manager."
        )
    return event


def get_time_travel_event():
    """Return the viewed point in time: an Event, the pre-first-event sentinel, or None."""
    return _time_travel_event.get()


def is_before_first_event():
    """True while the active time-travel view points before the first event."""
    return _time_travel_event.get() is _BEFORE_FIRST_EVENT
