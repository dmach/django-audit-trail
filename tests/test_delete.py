"""Soft delete: anchor revocation, idempotency, post-delete guards."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from django_audit_trail import AuditTrailActionForbidden, AuditTrailError, audit_trail_event
from django_audit_trail.context import _active_event
from tests.models import Article, ArticleState, ArticleTag, Tag


def _create(title="T", body="B", user=None):
    with audit_trail_event(user=user):
        article = Article()
        article.title = title
        article.body = body
        article.save()
    return article


@pytest.mark.django_db
def test_delete_revokes_only_the_anchor(alice):
    article = _create(user=alice)
    with audit_trail_event(user=alice) as event:
        article.delete()
    fresh = Article.all_objects.get(pk=article.pk)
    assert fresh.revoked_event_id == event.pk
    assert ArticleState.objects.count() == 1
    assert ArticleState.objects.get().revoked_event_id is None


@pytest.mark.django_db
def test_double_delete_is_idempotent_and_writes_nothing(alice):
    article = _create(user=alice)
    with audit_trail_event(user=alice) as first:
        article.delete()
    with audit_trail_event(user=alice):
        with CaptureQueriesContext(connection) as captured:
            result = article.delete()
    assert result == (0, {})
    assert captured.captured_queries == []
    fresh = Article.all_objects.get(pk=article.pk)
    assert fresh.revoked_event_id == first.pk


@pytest.mark.django_db
def test_delete_outside_event_context_raises_even_when_already_deleted(alice):
    article = _create(user=alice)
    with pytest.raises(AuditTrailError, match="audit_trail_event"):
        article.delete()
    with audit_trail_event(user=alice):
        article.delete()
    with pytest.raises(AuditTrailError, match="audit_trail_event"):
        article.delete()


@pytest.mark.django_db
def test_save_after_delete_is_forbidden(alice):
    article = _create(user=alice)
    with audit_trail_event(user=alice):
        article.delete()
    with pytest.raises(AuditTrailActionForbidden, match="deleted"):
        article.save()
    assert ArticleState.objects.count() == 1


@pytest.mark.django_db
def test_preassigned_revoked_event_on_a_new_instance_is_forbidden(alice):
    with audit_trail_event(user=alice) as event:
        article = Article()
        article.title = "T"
        article.body = "B"
        article.revoked_event = event
        with pytest.raises(AuditTrailActionForbidden, match="revocation"):
            article.save()
    assert Article.objects.count() == 0


@pytest.mark.django_db
def test_delete_unsaved_instance_raises_audit_trail_error():
    with pytest.raises(AuditTrailError, match="unsaved"):
        Article().delete()


@pytest.mark.django_db
def test_delete_return_values_mimic_django(alice):
    article = _create(user=alice)
    with audit_trail_event(user=alice):
        assert article.delete() == (1, {Article: 1})
        assert article.delete() == (0, {})


@pytest.mark.django_db
def test_history_stays_readable_after_delete(alice):
    article = _create(title="T", body="B", user=alice)
    with audit_trail_event(user=alice):
        article.title = "T2"
        article.save()
    with audit_trail_event(user=alice):
        article.delete()
    fresh = Article.all_objects.get(pk=article.pk)
    assert (fresh.title, fresh.body) == ("T2", "B")
    rows = list(fresh.states.order_by("created_event_id"))
    assert [row.title for row in rows] == ["T", "T2"]
    assert [row.revoked_event_id is None for row in rows] == [False, True]


@pytest.mark.django_db
def test_queryset_delete_is_forbidden(alice):
    article = _create(user=alice)
    with pytest.raises(AuditTrailActionForbidden, match="queryset"):
        Article.objects.filter(pk=article.pk).delete()
    # The refusal happens before any write; the row survives.
    assert Article.objects.filter(pk=article.pk).exists()


@pytest.mark.django_db
def test_delete_rejects_keep_parents_and_non_default_using(alice):
    article = _create(user=alice)
    with audit_trail_event(user=alice):
        with pytest.raises(AuditTrailActionForbidden, match="keep_parents"):
            article.delete(keep_parents=True)
        with pytest.raises(AuditTrailActionForbidden, match="multi-database"):
            article.delete(using="replica")
    assert Article.objects.filter(pk=article.pk).exists()


@pytest.mark.django_db
def test_late_delete_is_rejected(alice):
    with audit_trail_event(user=alice) as old_event:
        article = Article()
        article.title = "T"
        article.body = "B"
        article.save()
    with audit_trail_event(user=alice):
        article.title = "T2"
        article.save()

    view = Article.objects.get(pk=article.pk)
    with audit_trail_event(user=alice):
        token = _active_event.set(old_event)
        try:
            with pytest.raises(AuditTrailError, match="predates the current state"):
                view.delete()
        finally:
            _active_event.reset(token)

    assert Article.objects.get(pk=article.pk).revoked_event_id is None


@pytest.mark.django_db
def test_late_through_delete_is_rejected(alice):
    with audit_trail_event(user=alice) as old_event:
        pass
    with audit_trail_event(user=alice):
        article = Article()
        article.title = "T"
        article.body = "B"
        article.save()
        tag = Tag()
        tag.name = "x"
        tag.save()
    with audit_trail_event(user=alice):
        link = ArticleTag(article=article, tag=tag)
        link.save()

    view = ArticleTag.objects.get(pk=link.pk)
    with audit_trail_event(user=alice):
        token = _active_event.set(old_event)
        try:
            with pytest.raises(AuditTrailError, match="predates the current state"):
                view.delete()
        finally:
            _active_event.reset(token)

    assert ArticleTag.all_objects.get(pk=link.pk).revoked_event_id is None
