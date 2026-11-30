"""Models and managers for django_audit_trail.

Models must not be imported before the app registry is ready;
use the lazy ``__getattr__`` exported by the package instead.
"""

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from .exceptions import AuditTrailActionForbidden


class EventQuerySet(models.QuerySet):
    """Append-only guard: events must never change or disappear."""

    def update(self, **kwargs):
        raise AuditTrailActionForbidden(
            "Updating Event rows via the queryset API",
            reason="events are append-only and must go through the audit trail",
        )

    def delete(self):
        raise AuditTrailActionForbidden(
            "Deleting Event rows via the queryset API",
            reason="events are append-only and must go through the audit trail",
        )

    def bulk_create(self, objs, *args, **kwargs):
        raise AuditTrailActionForbidden(
            "Creating Event rows via bulk_create()",
            reason="bulk creation skips the audit_trail_event() context and the timeline ordering",
            alternative="Create events with Event.objects.create() inside audit_trail_event().",
        )


class Event(models.Model):
    """A point in the audit timeline (one transaction boundary).

    An event records the 5Ws of a change: who (`user`), what (the audited rows
    referencing it), when (`timestamp`), where (`http_request_id`) and why
    (`comment`). The primary key is the ordering basis of the timeline;
    `timestamp` is advisory metadata only. Events are append-only: save() on an
    existing instance and delete() raise, as do the corresponding queryset
    operations.
    """

    timestamp = models.DateTimeField(default=timezone.now, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    comment = models.TextField(null=True, blank=True)
    http_request_id = models.CharField(max_length=255, null=True, blank=True)

    objects = models.Manager.from_queryset(EventQuerySet)()
    # Django internals resolve through the base manager.
    # It must carry the same append-only guards, not a plain Manager that would bypass them.
    base = models.Manager.from_queryset(EventQuerySet)()

    class Meta:
        # Explicit label so django_audit_trail.models stays importable even when the app registry is not ready yet.
        app_label = "django_audit_trail"
        base_manager_name = "base"
        ordering = ("pk",)
        indexes = (
            models.Index(
                fields=["http_request_id"],
                name="django_audit_trail_event_http_request_id_idx",
                # Index only rows that actually carry a request id.
                condition=~Q(http_request_id="") & Q(http_request_id__isnull=False),
            ),
        )

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AuditTrailActionForbidden(
                "Modifying an existing event",
                reason="Event rows are append-only",
                alternative="Create a new Event instead.",
            )
        kwargs["force_insert"] = True
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AuditTrailActionForbidden(
            "Deleting an event",
            reason="Event rows are append-only",
        )

    def __str__(self):
        # Uses user_id (raw PK) so str() never triggers a user query.
        return f"Event {self.id} at {self.timestamp} by user:{self.user_id}"
