"""Manager visibility: objects hides revoked anchors, all_objects shows every row."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from django_audit_trail import AuditTrailError, audit_trail_event
from tests.models import Article, IsbnArticle


def _create(title="T", body="B", user=None):
    with audit_trail_event(user=user):
        article = Article()
        article.title = title
        article.body = body
        article.save()
    return article


@pytest.mark.django_db
def test_visibility_matrix_active_vs_revoked(alice):
    live = _create(title="A", user=alice)
    gone = _create(title="B", user=alice)
    with audit_trail_event(user=alice):
        gone.delete()

    assert Article.objects.count() == 1
    assert [a.pk for a in Article.objects.all()] == [live.pk]
    assert not Article.objects.filter(pk=gone.pk).exists()

    assert Article.all_objects.count() == 2
    assert {a.pk for a in Article.all_objects.all()} == {live.pk, gone.pk}
    assert Article.all_objects.filter(pk=gone.pk).exists()


@pytest.mark.django_db
def test_refresh_from_db_sees_actual_rows_not_the_filtered_view(alice):
    deleted = _create(title="D", user=alice)
    with audit_trail_event(user=alice):
        deleted.delete()
    live = _create(title="L", user=alice)

    # Pins base_manager_name = "all_objects": internals must reach the revoked row.
    fetched = Article.all_objects.get(pk=deleted.pk)
    fetched.refresh_from_db()
    assert fetched.revoked_event_id is not None

    fresh = Article.objects.get(pk=live.pk)
    fresh.refresh_from_db()
    assert fresh.title == "L"


@pytest.mark.django_db
def test_refresh_from_db_reloads_state_fields(alice):
    article = _create(title="v1", user=alice)
    fetched = Article.objects.get(pk=article.pk)
    assert fetched.title == "v1"

    with audit_trail_event(user=alice):
        article.title = "v2"
        article.save()
    assert fetched.title == "v1"

    fetched.refresh_from_db()
    assert fetched.title == "v2"
    assert fetched._snapshot_event_id is not None


@pytest.mark.django_db
def test_refresh_from_db_rejects_state_field_subsets(alice):
    article = _create(title="T", user=alice)
    fetched = Article.objects.get(pk=article.pk)
    with pytest.raises(AuditTrailError, match="state fields"):
        fetched.refresh_from_db(fields=["title"])
    assert fetched.title == "T"


@pytest.mark.django_db
def test_all_objects_list_reads_cost_exactly_two_queries(alice):
    with audit_trail_event(user=alice):
        for i in range(3):
            article = Article()
            article.title = f"T{i}"
            article.body = f"B{i}"
            article.save()
    with CaptureQueriesContext(connection) as captured:
        articles = list(Article.all_objects.all())
        for article in articles:
            assert article.title.startswith("T")
            assert article.body.startswith("B")
    assert len(captured.captured_queries) == 2


@pytest.mark.django_db
def test_refresh_from_db_updates_anchor_snapshot(alice):
    with audit_trail_event(user=alice):
        article = IsbnArticle(isbn="9780000000001")
        article.title = "T"
        article.save()

    fetched = IsbnArticle.objects.get(pk=article.pk)
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE tests_isbnarticle SET isbn = %s WHERE id = %s",
            ["9780000000002", article.pk],
        )

    fetched.refresh_from_db()
    assert fetched.isbn == "9780000000002"
    with audit_trail_event(user=alice):
        fetched.title = "T2"
        fetched.save()
