"""Invariants of the Event model and the audit_trail_event() context manager."""

import pytest
from django.db.models import Q
from django.db.models.deletion import ProtectedError

from django_audit_trail import AuditTrailActionForbidden, AuditTrailError, Event, audit_trail_event
from django_audit_trail.context import get_audit_trail_event


@pytest.mark.django_db
def test_audit_trail_event_creates_event(alice):
    with audit_trail_event(user=alice, http_request_id="req-1", comment="why it changed") as event:
        assert isinstance(event, Event)
        assert get_audit_trail_event() is event
        row = Event.objects.get(pk=event.pk)
        assert row.timestamp is not None
        assert row.user == alice
        assert row.http_request_id == "req-1"
        assert row.comment == "why it changed"
    # The event survives a clean exit.
    assert Event.objects.count() == 1


@pytest.mark.django_db
def test_http_request_id_is_validated_before_the_transaction(alice):
    for value, message in (
        ("x" * 256, "at most 255"),
        ("line\nbreak", "control characters"),
        (42, "string or None"),
    ):
        with pytest.raises(AuditTrailError, match=message):
            with audit_trail_event(user=alice, http_request_id=value):
                pass


@pytest.mark.django_db
def test_comment_is_validated_before_the_transaction(alice):
    with pytest.raises(AuditTrailError, match="comment must be a string or None"):
        with audit_trail_event(user=alice, comment=42):
            pass
    assert Event.objects.count() == 0


@pytest.mark.django_db
def test_user_with_events_is_protected(alice):
    Event.objects.create(user=alice)
    with pytest.raises(ProtectedError):
        alice.delete()


@pytest.mark.django_db
def test_audit_trail_event_without_optional_context(alice):
    with audit_trail_event() as event:
        assert event.user is None
        assert event.http_request_id is None
        assert event.comment is None


@pytest.mark.django_db
def test_rollback_leaves_no_event(alice):
    with pytest.raises(ValueError):
        with audit_trail_event(user=alice):
            raise ValueError("boom")
    assert Event.objects.count() == 0


@pytest.mark.django_db
def test_nesting_allocates_per_level_and_restores(alice, bob):
    with audit_trail_event(user=alice) as outer:
        with audit_trail_event(user=bob) as inner:
            assert outer.pk < inner.pk
            assert get_audit_trail_event() is inner
        assert get_audit_trail_event() is outer
    assert Event.objects.count() == 2


@pytest.mark.django_db
def test_nested_rollback_keeps_outer_event(alice, bob):
    with audit_trail_event(user=alice) as outer:
        with pytest.raises(RuntimeError):
            with audit_trail_event(user=bob):
                raise RuntimeError("inner failure")
        # The inner savepoint rolled back its own Event; the outer one persists.
        assert get_audit_trail_event() is outer
    assert Event.objects.count() == 1
    assert Event.objects.get().user == alice


@pytest.mark.django_db
def test_get_audit_trail_event_outside_context():
    with pytest.raises(AuditTrailError, match="audit_trail_event"):
        get_audit_trail_event()


@pytest.mark.django_db
def test_event_bulk_create_is_forbidden(alice):
    with pytest.raises(AuditTrailActionForbidden, match="bulk_create"):
        Event.objects.bulk_create([Event(user=alice)])


def test_event_timestamp_is_indexed_and_ordered_by_pk():
    assert Event._meta.get_field("timestamp").db_index is True
    assert Event._meta.ordering == ("pk",)


def test_event_http_request_id_has_a_partial_index():
    index = next(index for index in Event._meta.indexes if index.name == "django_audit_trail_event_http_request_id_idx")
    assert index.fields == ["http_request_id"]
    assert index.condition == (~Q(http_request_id="") & Q(http_request_id__isnull=False))


@pytest.mark.django_db
def test_events_are_append_only(alice, bob):
    """Every mutation vector raises AuditTrailActionForbidden; rows stay intact."""
    event = Event.objects.create(user=alice)

    event.user = bob
    with pytest.raises(AuditTrailActionForbidden, match="append-only"):
        event.save()

    with pytest.raises(AuditTrailActionForbidden, match="append-only"):
        event.delete()

    with pytest.raises(AuditTrailActionForbidden, match="append-only"):
        Event.objects.filter(pk=event.pk).update(user=bob)

    unreferenced = Event.objects.create(user=alice)
    with pytest.raises(AuditTrailActionForbidden, match="append-only"):
        Event.objects.filter(pk=unreferenced.pk).delete()

    # The base manager must not bypass the guards.
    with pytest.raises(AuditTrailActionForbidden, match="append-only"):
        Event.base.filter(pk=event.pk).update(user=bob)

    fresh = Event.objects.get(pk=event.pk)
    assert fresh.user == alice
    assert Event.objects.filter(pk=unreferenced.pk).exists()
