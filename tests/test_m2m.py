"""Audited M2M: link lifecycle, mutation refusal, visibility, binding, checks."""

import asyncio

import pytest
from django.apps import apps
from django.core.checks import run_checks
from django.db import connection, models
from django.test.utils import CaptureQueriesContext

from django_audit_trail import AuditTrailActionForbidden, AuditTrailError, audit_trail_event, audit_trail_time_travel
from django_audit_trail.checks import check_m2m_through_models_are_audited
from django_audit_trail.models import Event, _AuditedM2MDescriptor
from tests.helpers import deregister_new_models
from tests.models import Article, ArticleLabel, ArticleTag, Label, Tag


def _world(alice):
    """Create an article, a tag, and the link between them; return (article, tag, link, events)."""
    with audit_trail_event(user=alice) as created:
        article = Article()
        article.title = "T1"
        article.body = "B1"
        article.save()
        tag = Tag()
        tag.name = "x"
        tag.save()
        link = ArticleTag(article=article, tag=tag)
        link.save()
    return article, tag, link, {"create": created}


@pytest.mark.django_db
def test_link_lifecycle_records_events_and_soft_deletes(alice):
    article, tag, link, events = _world(alice)
    assert [t.pk for t in article.tags.all()] == [tag.pk]
    with audit_trail_event(user=alice) as deleted:
        link.delete()
    assert list(article.tags.all()) == []
    revoked = ArticleTag.all_objects.get(pk=link.pk)
    assert revoked.revoked_event_id == deleted.pk
    # Both mutations are points on the event timeline.
    assert Event.objects.filter(pk__in=[events["create"].pk, deleted.pk]).count() == 2


@pytest.mark.django_db
def test_updating_an_anchor_only_link_is_forbidden(alice):
    _article, tag, link, _ = _world(alice)
    with audit_trail_event(user=alice):
        other = Tag()
        other.name = "y"
        other.save()

    with audit_trail_event(user=alice):
        link.tag = other
        with pytest.raises(AuditTrailActionForbidden, match="anchor-only"):
            link.save()

    fresh = ArticleTag.all_objects.get(pk=link.pk)
    assert fresh.tag_id == tag.pk


@pytest.mark.django_db
def test_add_is_forbidden_and_names_the_alternative(alice):
    article, tag, _, _ = _world(alice)
    with pytest.raises(AuditTrailActionForbidden, match="Manage the ArticleTag through-model instances"):
        article.tags.add(tag)


@pytest.mark.django_db
def test_remove_clear_set_are_forbidden(alice):
    article, tag, _, _ = _world(alice)
    for call in (
        lambda: article.tags.remove(tag),
        lambda: article.tags.clear(),
        lambda: article.tags.set([]),
    ):
        with pytest.raises(AuditTrailActionForbidden, match="audited many-to-many relation"):
            call()


@pytest.mark.django_db
def test_create_and_get_or_create_are_forbidden(alice):
    article, _, _, _ = _world(alice)
    with pytest.raises(AuditTrailActionForbidden, match="audited many-to-many relation"):
        article.tags.create(name="y")
    with pytest.raises(AuditTrailActionForbidden, match="audited many-to-many relation"):
        article.tags.get_or_create(name="z")


@pytest.mark.django_db
def test_async_mutation_variants_hit_the_same_refusal(alice):
    # Pins the descriptor's delegation assumption: every async variant must reach
    # the same refusal as its sync counterpart, however Django implements it.
    article, tag, _, _ = _world(alice)
    coros = (
        article.tags.aadd(tag),
        article.tags.aremove(tag),
        article.tags.aclear(),
        article.tags.aset([]),
        article.tags.acreate(name="y"),
        article.tags.aget_or_create(name="z"),
        article.tags.aupdate_or_create(name="w"),
    )
    for coro in coros:
        with pytest.raises(AuditTrailActionForbidden, match="audited many-to-many relation"):
            asyncio.run(coro)


@pytest.mark.django_db
def test_creating_a_link_outside_an_event_raises(alice):
    article, tag, _, _ = _world(alice)
    link = ArticleTag(article=article, tag=tag)
    with pytest.raises(AuditTrailError, match="audit_trail_event"):
        link.save()


def _loose_ref_model():
    """A plain model with an M2M to Article using the auto-generated through table."""
    return type(
        "LooseRef",
        (models.Model,),
        {
            "__module__": __name__,
            "refs": models.ManyToManyField(Article),
            "Meta": type("Meta", (), {"app_label": "tests"}),
        },
    )


@pytest.mark.django_db
def test_e003_flags_auto_generated_through():
    before = set(apps.all_models["tests"])
    _bad = _loose_ref_model()
    try:
        findings = check_m2m_through_models_are_audited()
    finally:
        deregister_new_models("tests", before)
    assert any(f.id == "audit.E003" and "LooseRef.refs" in f.msg for f in findings)
    # The shipped fixtures all use audited through models.
    assert [f for f in run_checks() if f.id == "audit.E003"] == []


@pytest.mark.django_db
def test_runtime_refusal_does_not_depend_on_checks(alice):
    before = set(apps.all_models["tests"])
    bad = _loose_ref_model()
    try:
        # The class_prepared receiver must install the descriptor even though
        # ready() ran before this model existed.
        assert isinstance(bad.refs, _AuditedM2MDescriptor)
        # Unsaved with a hand-set pk: the refusal fires before any database access.
        ref = bad()
        ref.pk = 1
        with audit_trail_event(user=alice):
            article = Article()
            article.title = "t"
            article.body = "b"
            article.save()
        with pytest.raises(AuditTrailActionForbidden, match="explicit through model"):
            ref.refs.add(article)
    finally:
        deregister_new_models("tests", before)


@pytest.mark.django_db
def test_link_visibility_follows_time_travel(alice):
    with audit_trail_event(user=alice) as n1:
        article = Article()
        article.title = "T1"
        article.body = "B1"
        article.save()
        tag = Tag()
        tag.name = "x"
        tag.save()
    with audit_trail_event(user=alice) as n2:
        ArticleTag(article=article, tag=tag).save()
    with audit_trail_event(user=alice) as n3:
        article.title = "T2"
        article.save()
    with audit_trail_event(user=alice) as n4:
        ArticleTag.objects.get().delete()

    with audit_trail_time_travel(n1):
        assert list(Article.objects.get().tags.all()) == []
    with audit_trail_time_travel(n2):
        assert [t.pk for t in Article.objects.get().tags.all()] == [tag.pk]
    with audit_trail_time_travel(n3):
        assert [t.pk for t in Article.objects.get().tags.all()] == [tag.pk]
    with audit_trail_time_travel(n4):
        assert list(Article.objects.get().tags.all()) == []


@pytest.mark.django_db
def test_relation_access_is_bound_to_the_loading_context(alice):
    _article, tag, _, events = _world(alice)
    present = Article.objects.get()
    with audit_trail_time_travel(events["create"]):
        with pytest.raises(AuditTrailError, match="Re-fetch"):
            present.tags.all()
        historical = Article.objects.get()
    with pytest.raises(AuditTrailError, match="Re-fetch"):
        historical.tags.all()
    # Re-entering the same point re-enables access.
    with audit_trail_time_travel(events["create"]):
        assert [t.pk for t in historical.tags.all()] == [tag.pk]


@pytest.mark.django_db
def test_reverse_direction_is_filtered_and_guarded(alice):
    article, tag, link, events = _world(alice)
    assert [a.pk for a in tag.articles.all()] == [article.pk]
    with audit_trail_event(user=alice):
        link.delete()
    assert list(tag.articles.all()) == []
    present_tag = Tag.objects.get()
    with audit_trail_time_travel(events["create"]):
        with pytest.raises(AuditTrailError, match="Re-fetch"):
            present_tag.articles.all()


@pytest.mark.django_db
def test_non_audited_target_works_end_to_end(alice):
    with audit_trail_event(user=alice) as e1:
        article = Article()
        article.title = "T1"
        article.body = "B1"
        article.save()
        label = Label.objects.create(name="L")
        link = ArticleLabel(article=article, label=label)
        link.save()
    assert [l.pk for l in article.labels.all()] == [label.pk]
    assert [a.pk for a in label.articles.all()] == [article.pk]
    with audit_trail_event(user=alice) as _e2:
        link.delete()
    assert list(article.labels.all()) == []
    assert list(label.articles.all()) == []
    with audit_trail_time_travel(e1):
        assert [l.pk for l in Article.objects.get().labels.all()] == [label.pk]


@pytest.mark.django_db
def test_tags_read_costs_two_queries(alice):
    # One join query for the targets plus one batched active-states prefetch
    # (the documented anchor/state split read budget); no per-link queries.
    article, tag, _, _ = _world(alice)
    with audit_trail_event(user=alice):
        second = Tag()
        second.name = "y"
        second.save()
        ArticleTag(article=article, tag=second).save()
    with CaptureQueriesContext(connection) as captured:
        assert sorted(t.pk for t in article.tags.all()) == sorted([tag.pk, second.pk])
    assert len(captured.captured_queries) == 2


@pytest.mark.django_db
def test_prefetch_related_hides_revoked_links(alice):
    with audit_trail_event(user=alice) as e1:
        article = Article()
        article.title = "T1"
        article.body = "B1"
        article.save()
        tag = Tag()
        tag.name = "x"
        tag.save()
        ArticleTag(article=article, tag=tag).save()
    with audit_trail_event(user=alice) as _e2:
        ArticleTag.objects.get().delete()

    articles = list(Article.objects.prefetch_related("tags"))
    assert [t.pk for t in articles[0].tags.all()] == []
    with audit_trail_time_travel(e1):
        past = list(Article.objects.prefetch_related("tags"))
        assert [t.pk for t in past[0].tags.all()] == [tag.pk]


@pytest.mark.django_db
def test_revoked_link_does_not_leak_through_another_active_link(alice):
    with audit_trail_event(user=alice) as created:
        first = Article()
        first.title = "first"
        first.body = "b"
        first.save()
        second = Article()
        second.title = "second"
        second.body = "b"
        second.save()
        tag = Tag()
        tag.name = "shared"
        tag.save()
        first_link = ArticleTag(article=first, tag=tag)
        first_link.save()
        ArticleTag(article=second, tag=tag).save()

    with audit_trail_event(user=alice):
        first_link.delete()

    assert list(first.tags.all()) == []
    assert [t.pk for t in second.tags.all()] == [tag.pk]
    assert [a.pk for a in tag.articles.all()] == [second.pk]
    with audit_trail_time_travel(created):
        past = Article.objects.get(pk=first.pk)
        assert [t.pk for t in past.tags.all()] == [tag.pk]


@pytest.mark.django_db
def test_counting_methods_apply_link_visibility(alice):
    article, _tag, link, events = _world(alice)
    assert article.tags.count() == 1
    assert article.tags.exists() is True
    assert len(article.tags.all()) == 1

    with audit_trail_event(user=alice):
        link.delete()

    assert article.tags.count() == 0
    assert article.tags.exists() is False
    assert len(article.tags.all()) == 0
    with audit_trail_time_travel(events["create"]):
        past = Article.objects.get(pk=article.pk)
        assert past.tags.count() == 1


@pytest.mark.django_db
def test_private_through_mutators_are_forbidden(alice):
    article, tag, _, _ = _world(alice)
    for call in (
        lambda: article.tags._add_items(tag),
        lambda: article.tags._remove_items(tag),
        lambda: article.tags._clear_base(),
    ):
        with pytest.raises(AuditTrailActionForbidden, match="audited many-to-many relation"):
            call()


@pytest.mark.django_db
def test_m2m_queryset_built_inside_travel_cannot_be_evaluated_outside(alice):
    article, _, _, events = _world(alice)
    with audit_trail_time_travel(events["create"]):
        past = Article.objects.get(pk=article.pk)
        queryset = past.tags.all()
    with pytest.raises(AuditTrailError, match="different audit context"):
        list(queryset)


@pytest.mark.django_db
def test_m2m_queryset_built_outside_cannot_be_evaluated_inside_travel(alice):
    article, _, _, events = _world(alice)
    queryset = article.tags.all()
    with audit_trail_time_travel(events["create"]):
        with pytest.raises(AuditTrailError, match="different audit context"):
            list(queryset)
