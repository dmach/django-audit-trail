"""Tamper surface: queryset-level writes and partial reads are refused."""

import pytest

from django_audit_trail import AuditTrailActionForbidden, audit_trail_event
from django_audit_trail.models import Event
from tests.models import Article, ArticleState


def _create(title="T", body="B", user=None):
    with audit_trail_event(user=user):
        article = Article()
        article.title = title
        article.body = body
        article.save()
    return article


@pytest.mark.django_db
def test_queryset_update_is_forbidden(alice):
    article = _create(user=alice)
    with pytest.raises(AuditTrailActionForbidden, match="queryset"):
        Article.objects.filter(pk=article.pk).update(created_event_id=1)
    assert Article.all_objects.get(pk=article.pk).created_event_id == article.created_event_id


@pytest.mark.django_db
def test_queryset_bulk_create_is_forbidden(alice):
    with pytest.raises(AuditTrailActionForbidden, match="bulk_create"):
        Article.objects.bulk_create([Article()])
    assert Article.objects.count() == 0


@pytest.mark.django_db
def test_queryset_bulk_update_is_forbidden(alice):
    article = _create(user=alice)
    with pytest.raises(AuditTrailActionForbidden, match="bulk_update"):
        Article.objects.bulk_update([article], ["id"])
    assert Article.all_objects.get(pk=article.pk).created_event_id == article.created_event_id


@pytest.mark.django_db
def test_queryset_defer_is_forbidden(alice):
    with pytest.raises(AuditTrailActionForbidden, match="partial rows"):
        Article.objects.defer("created_event")


@pytest.mark.django_db
def test_queryset_only_is_forbidden(alice):
    with pytest.raises(AuditTrailActionForbidden, match="partial rows"):
        Article.objects.only("id")


@pytest.mark.django_db
def test_values_and_values_list_are_forbidden(alice):
    _create(user=alice)
    with pytest.raises(AuditTrailActionForbidden, match="values"):
        Article.objects.values("id")
    with pytest.raises(AuditTrailActionForbidden, match="values_list"):
        Article.objects.values_list("id", flat=True)


@pytest.mark.django_db
def test_raw_is_forbidden(alice):
    _create(user=alice)
    with pytest.raises(AuditTrailActionForbidden, match="raw"):
        list(Article.objects.raw("SELECT id FROM tests_article"))


@pytest.mark.django_db
def test_state_queryset_update_is_forbidden(alice):
    _create(user=alice)
    with pytest.raises(AuditTrailActionForbidden, match="state rows"):
        ArticleState.objects.update(title="X")
    assert ArticleState.objects.get().title == "T"


@pytest.mark.django_db
def test_state_queryset_delete_is_forbidden(alice):
    _create(user=alice)
    with pytest.raises(AuditTrailActionForbidden, match="state rows"):
        ArticleState.objects.delete()
    assert ArticleState.objects.count() == 1


@pytest.mark.django_db
def test_state_instance_writes_are_forbidden(alice):
    article = _create(user=alice)
    state = ArticleState.objects.get()
    event = Event.objects.get()

    state.title = "rewritten"
    with pytest.raises(AuditTrailActionForbidden, match="state row"):
        state.save()
    with pytest.raises(AuditTrailActionForbidden, match="save_base"):
        state.save_base()
    with pytest.raises(AuditTrailActionForbidden, match="state row"):
        state.delete()
    with pytest.raises(AuditTrailActionForbidden, match="state row"):
        ArticleState.objects.create(anchor=article, created_event=event, title="forged", body="")

    state.refresh_from_db()
    assert (state.title, state.body) == ("T", "B")
    assert ArticleState.objects.count() == 1
    assert Article.all_objects.get(pk=article.pk).title == "T"
