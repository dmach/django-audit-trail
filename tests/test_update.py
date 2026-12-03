"""Update path: state history, clobbering, no-op skip, snapshot tracking."""

import pytest
from django.db import DataError, connection
from django.test.utils import CaptureQueriesContext

from django_audit_trail import AuditTrailActionForbidden, AuditTrailError, audit_trail_event
from tests.models import Article, ArticleState, IsbnArticle


def _create(title="T", body="B", user=None):
    with audit_trail_event(user=user):
        article = Article()
        article.title = title
        article.body = body
        article.save()
    return article


@pytest.mark.django_db
def test_update_writes_one_new_row_and_revokes_the_previous(alice):
    article = _create(user=alice)
    first = ArticleState.objects.get()
    with audit_trail_event(user=alice) as event:
        article.title = "T2"
        article.save()
    assert ArticleState.objects.count() == 2
    first.refresh_from_db()
    assert first.revoked_event_id == event.pk
    new = ArticleState.objects.exclude(pk=first.pk).get()
    assert (new.created_event_id, new.revoked_event_id) == (event.pk, None)
    assert new.title == "T2"
    assert article.title == "T2"


@pytest.mark.django_db
def test_read_after_write_on_a_saved_instance(alice):
    article = _create(title="T", body="B", user=alice)
    article.title = "T2"
    # The pending draft must be visible before save(), matching an unsaved instance.
    assert article.title == "T2"
    assert article.body == "B"
    with audit_trail_event(user=alice):
        article.save()
    assert article.title == "T2"


@pytest.mark.django_db
def test_update_copies_untouched_fields_from_the_active_state(alice):
    article = _create(title="T", body="B", user=alice)
    with audit_trail_event(user=alice):
        article.title = "T2"
        article.save()
    new = ArticleState.objects.filter(revoked_event__isnull=True).get()
    assert (new.title, new.body) == ("T2", "B")


@pytest.mark.django_db
def test_noop_save_writes_nothing_but_still_checks_the_snapshot(alice):
    article = _create(user=alice)
    fetched = Article.objects.get(pk=article.pk)
    value = fetched.title
    with audit_trail_event(user=alice):
        with CaptureQueriesContext(connection) as captured:
            fetched.title = value
            fetched.save()
    # The lock and the fresh-state re-check are mandatory; only the writes are skipped.
    assert len(captured.captured_queries) == 2
    assert ArticleState.objects.count() == 1
    assert ArticleState.objects.get().revoked_event_id is None


@pytest.mark.django_db
def test_history_rows_follow_the_mutation_sequence(alice):
    with audit_trail_event(user=alice) as create_event:
        article = Article()
        article.title = "T"
        article.body = "B"
        article.save()
    events = [create_event]
    for i in range(3):
        with audit_trail_event(user=alice) as event:
            article.title = f"U{i}"
            article.save()
        events.append(event)
    rows = list(ArticleState.objects.order_by("created_event_id"))
    assert [row.created_event_id for row in rows] == [e.pk for e in events]
    assert [row.title for row in rows] == ["T", "U0", "U1", "U2"]


@pytest.mark.django_db
def test_update_outside_event_context_raises(alice):
    article = _create(user=alice)
    article.title = "X"
    with pytest.raises(AuditTrailError, match="audit_trail_event"):
        article.save()
    assert ArticleState.objects.count() == 1


@pytest.mark.django_db
def test_noop_save_outside_event_context_also_raises(alice):
    # The event requirement is uniform: even a save that changes nothing needs one.
    article = _create(user=alice)
    with pytest.raises(AuditTrailError, match="audit_trail_event"):
        article.save()


@pytest.mark.django_db
def test_fresh_fetch_after_update_reads_new_values(alice):
    article = _create(title="T", body="B", user=alice)
    with audit_trail_event(user=alice):
        article.title = "T2"
        article.save()
    fresh = Article.objects.get(pk=article.pk)
    assert (fresh.title, fresh.body) == ("T2", "B")


@pytest.mark.django_db
def test_repeated_updates_keep_every_value_in_history(alice):
    article = _create(user=alice)
    for value in ("V1", "V2"):
        with audit_trail_event(user=alice):
            article.title = value
            article.save()
    rows = list(ArticleState.objects.order_by("created_event_id"))
    assert [row.title for row in rows] == ["T", "V1", "V2"]
    assert [row.revoked_event_id is None for row in rows] == [False, False, True]


@pytest.mark.django_db
def test_snapshot_event_id_is_set_on_fetch(alice):
    article = _create(user=alice)
    active = ArticleState.objects.filter(revoked_event__isnull=True).get()
    fetched = Article.objects.get(pk=article.pk)
    assert fetched.title  # resolve the state
    assert fetched._snapshot_event_id == active.created_event_id


@pytest.mark.django_db
def test_snapshot_event_id_tracks_the_update_event(alice):
    article = _create(user=alice)
    with audit_trail_event(user=alice) as event:
        article.title = "T2"
        article.save()
    assert article._snapshot_event_id == event.pk


@pytest.mark.django_db
def test_stale_snapshot_write_is_rejected(alice, bob):
    article = _create(title="T", body="B", user=alice)

    # alice reads v1
    alice_view = Article.objects.get(pk=article.pk)

    # bob creates v2
    with audit_trail_event(user=bob):
        bob_view = Article.objects.get(pk=article.pk)
        bob_view.title = "bob"
        bob_view.save()

    # alice changes v1 and attempts to overwrite bob's changes
    with audit_trail_event(user=alice):
        alice_view.body = "alice"
        with pytest.raises(AuditTrailError, match="stale"):
            alice_view.save()

    # check that bob's v2 survived
    fresh = Article.objects.get(pk=article.pk)
    assert (fresh.title, fresh.body) == ("bob", "B")


@pytest.mark.django_db
def test_manual_pk_instance_is_rejected_instead_of_silently_nooping(alice):
    with audit_trail_event(user=alice):
        article = Article(pk=999)
        # Assigning a state field cannot resolve a non-existent active state.
        with pytest.raises(AuditTrailError, match="exactly one active state"):
            article.title = "x"
        # Saving the bare instance is refused by the immutable-anchor guard.
        with pytest.raises(AuditTrailError, match="immutable"):
            article.save()
    assert ArticleState.objects.count() == 0


@pytest.mark.django_db
def test_anchor_field_change_is_rejected(alice):
    with audit_trail_event(user=alice):
        article = IsbnArticle(isbn="9780000000001")
        article.title = "T"
        article.save()

    article.isbn = "9780000000002"
    with pytest.raises(AuditTrailActionForbidden, match="anchor field"):
        with audit_trail_event(user=alice):
            article.save()

    assert IsbnArticle.objects.get(pk=article.pk).isbn == "9780000000001"


@pytest.mark.django_db
def test_save_rejects_update_fields(alice):
    article = _create(user=alice)
    article.title = "X"
    with audit_trail_event(user=alice):
        with pytest.raises(AuditTrailActionForbidden, match="update_fields"):
            article.save(update_fields=["title"])
    assert ArticleState.objects.count() == 1


@pytest.mark.django_db
def test_save_rejects_force_update_and_force_insert_on_existing(alice):
    article = _create(user=alice)
    with audit_trail_event(user=alice):
        with pytest.raises(AuditTrailActionForbidden, match="force_update"):
            article.save(force_update=True)
        with pytest.raises(AuditTrailActionForbidden, match="force_insert"):
            article.save(force_insert=True)


@pytest.mark.django_db
def test_save_rejects_non_default_using(alice):
    article = _create(user=alice)
    with audit_trail_event(user=alice):
        with pytest.raises(AuditTrailActionForbidden, match="multi-database"):
            article.save(using="replica")

    with audit_trail_event(user=alice):
        new = Article()
        new.title = "X"
        new.body = "Y"
        with pytest.raises(AuditTrailActionForbidden, match="multi-database"):
            new.save(using="replica")


@pytest.mark.django_db
def test_save_rejects_an_instance_loaded_from_another_database(alice):
    article = _create(user=alice)
    article._state.db = "replica"
    with audit_trail_event(user=alice):
        with pytest.raises(AuditTrailActionForbidden, match="multi-database"):
            article.save()


@pytest.mark.django_db
def test_query_count_for_dirty_save_and_delete(alice):
    article = _create(user=alice)
    fetched = Article.objects.get(pk=article.pk)
    fetched.title = "T2"
    with audit_trail_event(user=alice):
        with CaptureQueriesContext(connection) as captured:
            fetched.save()
    # anchor lock + fresh active state + revoke + insert
    assert len(captured.captured_queries) == 4

    with audit_trail_event(user=alice):
        with CaptureQueriesContext(connection) as captured:
            fetched.delete()
    # anchor lock + active state read + revocation update
    assert len(captured.captured_queries) == 3


@pytest.mark.django_db
def test_failed_create_then_resave_raises_audit_trail_error(alice):
    article = Article()
    article.title = "x" * 300
    article.body = "b"
    with pytest.raises(DataError):
        with audit_trail_event(user=alice):
            article.save()

    article.title = "ok"
    with audit_trail_event(user=alice):
        with pytest.raises(AuditTrailError, match="provenance"):
            article.save()
