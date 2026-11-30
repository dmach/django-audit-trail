"""Time travel: read-only past views, context exclusivity, instance binding."""

import copy
import pickle
from datetime import datetime, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from django_audit_trail import (
    AuditTrailError,
    BeforeFirstEvent,
    audit_trail_event,
    audit_trail_time_travel,
    is_before_first_event,
)
from django_audit_trail.context import _BEFORE_FIRST_EVENT
from django_audit_trail.models import Event
from tests.models import Article


def _setup(alice, delete=False):
    """Create an article, update its title, then its body; return (article, events)."""
    with audit_trail_event(user=alice) as created:
        article = Article()
        article.title = "T1"
        article.body = "B1"
        article.save()
    with audit_trail_event(user=alice) as titled:
        article.title = "T2"
        article.save()
    with audit_trail_event(user=alice) as bodied:
        article.body = "B3"
        article.save()
    events = {"create": created, "title": titled, "body": bodied}
    if delete:
        with audit_trail_event(user=alice) as deleted:
            article.delete()
        events["delete"] = deleted
    return article, events


@pytest.mark.django_db
def test_proxy_shows_the_values_at_the_traveled_point(alice):
    _, events = _setup(alice)
    with audit_trail_time_travel(events["title"]):
        article = Article.objects.get()
        assert (article.title, article.body) == ("T2", "B1")
        assert Article.objects.count() == 1
    present = Article.objects.get()
    assert (present.title, present.body) == ("T2", "B3")


@pytest.mark.django_db
def test_anchors_are_visible_only_between_creation_and_deletion(alice, bob):
    with audit_trail_event(user=alice) as early_created:
        early = Article()
        early.title = "early"
        early.body = "b"
        early.save()
    with audit_trail_event(user=bob) as late_created:
        late = Article()
        late.title = "late"
        late.body = "b"
        late.save()
    with audit_trail_event(user=alice) as early_deleted:
        early.delete()

    # Created after the point: invisible. Deleted before the point: visible.
    with audit_trail_time_travel(early_created):
        assert [a.pk for a in Article.objects.all()] == [early.pk]
    with audit_trail_time_travel(late_created):
        assert sorted(a.pk for a in Article.objects.all()) == sorted([early.pk, late.pk])
    with audit_trail_time_travel(early_deleted):
        assert [a.pk for a in Article.objects.all()] == [late.pk]


@pytest.mark.django_db
def test_datetime_resolves_to_the_latest_event_not_after_it(alice):
    _, events = _setup(alice)
    point = events["title"].timestamp + (events["body"].timestamp - events["title"].timestamp) / 2
    with audit_trail_time_travel(point):
        article = Article.objects.get()
        assert (article.title, article.body) == ("T2", "B1")


@pytest.mark.django_db
def test_datetime_before_all_events_sees_an_empty_world(alice):
    _, events = _setup(alice)
    point = events["create"].timestamp - timedelta(seconds=1)
    with audit_trail_time_travel(point):
        assert Article.objects.count() == 0
        assert Article.all_objects.count() == 0


@pytest.mark.django_db
def test_states_relation_keeps_full_history_under_travel(alice):
    _, events = _setup(alice)
    full = Article.objects.get().states.count()
    assert full == 3
    with audit_trail_time_travel(events["title"]):
        assert Article.objects.get().states.count() == full


@pytest.mark.django_db
def test_saving_and_deleting_are_forbidden_during_travel(alice):
    _, events = _setup(alice)
    with audit_trail_time_travel(events["title"]):
        article = Article.objects.get()
        with pytest.raises(AuditTrailError, match="audit_trail_time_travel"):
            article.save()
        with pytest.raises(AuditTrailError, match="audit_trail_time_travel"):
            article.delete()


@pytest.mark.django_db
def test_event_and_travel_contexts_exclude_each_other(alice):
    _, events = _setup(alice)
    with audit_trail_time_travel(events["title"]):
        with pytest.raises(AuditTrailError, match="audit_trail_time_travel"):
            with audit_trail_event(user=alice):
                pass
    with audit_trail_event(user=alice):
        with pytest.raises(AuditTrailError, match="audit_trail_event"):
            with audit_trail_time_travel(events["title"]):
                pass


@pytest.mark.django_db
def test_instances_are_bound_to_the_context_they_were_loaded_in(alice):
    _, events = _setup(alice)
    present = Article.objects.get()
    with audit_trail_time_travel(events["title"]):
        with pytest.raises(AuditTrailError, match="Re-fetch"):
            _ = present.title
        # Writes are bound to the load context as well.
        with pytest.raises(AuditTrailError, match="Re-fetch"):
            present.title = "nope"
        historical = Article.objects.get()
    with pytest.raises(AuditTrailError, match="Re-fetch"):
        _ = historical.title
    with pytest.raises(AuditTrailError, match="Re-fetch"):
        historical.title = "nope"
    # Re-entering the same point re-enables access.
    with audit_trail_time_travel(events["title"]):
        assert historical.title == "T2"


@pytest.mark.django_db
def test_travel_bound_instances_cannot_be_written_outside_their_context(alice):
    _, events = _setup(alice)
    with audit_trail_time_travel(events["title"]):
        historical = Article.objects.get()

    with audit_trail_event(user=alice):
        with pytest.raises(AuditTrailError, match="Re-fetch"):
            historical.save()
        with pytest.raises(AuditTrailError, match="Re-fetch"):
            historical.delete()

    present = Article.objects.get(pk=historical.pk)
    assert present.revoked_event_id is None


@pytest.mark.django_db
def test_nested_travel_innermost_point_wins(alice):
    _, events = _setup(alice)
    with audit_trail_time_travel(events["title"]):
        assert Article.objects.get().body == "B1"
        with audit_trail_time_travel(events["body"]):
            assert Article.objects.get().body == "B3"
        assert Article.objects.get().body == "B1"


@pytest.mark.django_db
def test_list_read_costs_two_queries_under_travel(alice, bob):
    for user in (alice, bob, alice):
        with audit_trail_event(user=user):
            article = Article()
            article.title = "t"
            article.body = "b"
            article.save()
        with audit_trail_event(user=user):
            article.title = "t2"
            article.save()
    latest = Event.objects.order_by("-pk").first()
    with audit_trail_time_travel(latest):
        with CaptureQueriesContext(connection) as captured:
            for article in Article.objects.all():
                assert (article.title, article.body) == ("t2", "b")
    assert len(captured.captured_queries) == 2


@pytest.mark.django_db
def test_queryset_built_inside_travel_cannot_be_evaluated_outside(alice):
    _, events = _setup(alice)
    with audit_trail_time_travel(events["title"]):
        queryset = Article.objects.all()
    with pytest.raises(AuditTrailError, match="different audit context"):
        list(queryset)
    with pytest.raises(AuditTrailError, match="different audit context"):
        queryset.count()


@pytest.mark.django_db
def test_queryset_built_outside_cannot_be_evaluated_inside_travel(alice):
    _, events = _setup(alice)
    queryset = Article.objects.all()
    with audit_trail_time_travel(events["title"]):
        with pytest.raises(AuditTrailError, match="different audit context"):
            list(queryset)


def test_time_travel_rejects_a_naive_datetime():
    with pytest.raises(AuditTrailError, match="timezone-aware"):
        with audit_trail_time_travel(datetime.now()):
            pass


def test_time_travel_rejects_none_and_non_event_objects():
    for point in (None, "now", 42):
        with pytest.raises(AuditTrailError, match="Event instance"):
            with audit_trail_time_travel(point):
                pass


def test_time_travel_rejects_an_unsaved_event():
    with pytest.raises(AuditTrailError, match="saved Event"):
        with audit_trail_time_travel(Event()):
            pass


def test_before_first_event_is_a_deepcopy_safe_singleton():
    sentinel = BeforeFirstEvent()
    assert sentinel is _BEFORE_FIRST_EVENT
    assert copy.copy(sentinel) is sentinel
    assert copy.deepcopy(sentinel) is sentinel
    assert pickle.loads(pickle.dumps(sentinel)) is sentinel


@pytest.mark.django_db
def test_before_first_event_sentinel_is_named_and_queryable(alice):
    assert repr(_BEFORE_FIRST_EVENT) == "<before first event>"
    assert is_before_first_event() is False
    _, events = _setup(alice)
    point = events["create"].timestamp - timedelta(seconds=1)
    with audit_trail_time_travel(point):
        assert is_before_first_event() is True
    assert is_before_first_event() is False
