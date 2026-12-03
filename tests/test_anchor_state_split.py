"""Anchor/State split: companion model, transparent proxy, create-path invariants."""

import pytest
from django.apps import apps
from django.db import IntegrityError, connection, models
from django.test.utils import CaptureQueriesContext

from django_audit_trail import AuditTrailActionForbidden, AuditTrailError, Event, audit_trail_event
from django_audit_trail.models import (
    AuditedModel,
    _one_active_state_constraint_name,
    _StateField,
    _StateRelationField,
)
from tests.helpers import deregister_new_models
from tests.models import Article, ArticleState, IsbnArticle, IsbnArticleState, Notebook, NotebookState


def _create(title="T", body="B", user=None):
    with audit_trail_event(user=user):
        article = Article()
        article.title = title
        article.body = body
        article.save()
    return article


def test_split_creates_companion_model_and_keeps_state_namespace():
    assert Article._state_model is ArticleState
    assert {f.name for f in ArticleState._meta.get_fields()} == {
        "id",
        "anchor",
        "created_event",
        "revoked_event",
        "title",
        "body",
    }
    # The declared State class stays as a harmless namespace for introspection.
    assert isinstance(vars(Article)["State"], type)
    assert hasattr(Article.State, "title")
    # Two audited models coexist with independent companions.
    assert Notebook._state_model is NotebookState
    assert NotebookState is not ArticleState
    assert {f.name for f in NotebookState._meta.get_fields()} == {
        "id",
        "anchor",
        "created_event",
        "revoked_event",
        "text",
    }


@pytest.mark.django_db
def test_proxy_round_trip(alice):
    assert isinstance(Article.title, _StateField)  # class-level access returns the proxy
    article = Article()
    article.title = "Hello"
    article.body = "World"
    assert article.title == "Hello"  # read-back from the in-memory draft
    assert {"title", "body"} <= set(dir(article))
    with audit_trail_event(user=alice):
        article.save()
    fetched = Article.objects.get(pk=article.pk)
    assert fetched.title == "Hello"
    assert fetched.body == "World"


@pytest.mark.django_db
def test_create_writes_one_anchor_row_and_one_state_row(alice):
    with audit_trail_event(user=alice) as event:
        article = Article()
        article.title = "T"
        article.body = "B"
        article.save()
    assert Article.objects.count() == 1
    assert ArticleState.objects.count() == 1
    state = ArticleState.objects.get()
    assert state.anchor_id == article.pk
    assert state.created_event_id == event.pk
    assert state.revoked_event_id is None
    assert (state.title, state.body) == ("T", "B")
    assert article.created_event_id == event.pk


@pytest.mark.django_db
def test_create_outside_event_context_raises():
    article = Article()
    article.title = "T"
    with pytest.raises(AuditTrailError, match="audit_trail_event"):
        article.save()
    assert Article.objects.count() == 0
    assert ArticleState.objects.count() == 0


@pytest.mark.django_db
def test_preassigned_created_event_is_rejected(alice):
    event = Event.objects.create(user=alice)
    article = Article(created_event=event)
    with pytest.raises(AuditTrailActionForbidden, match="creation event"):
        article.save()
    assert Article.objects.count() == 0


@pytest.mark.django_db
def test_saved_anchor_identity_is_immutable(alice):
    with audit_trail_event(user=alice) as event:
        article = Article()
        article.title = "T"
        article.save()
    other = Event.objects.create(user=alice)
    article.created_event = other
    with pytest.raises(AuditTrailActionForbidden, match="immutable"):
        article.save()
    article.created_event = event
    article.pk = 999
    with pytest.raises(AuditTrailActionForbidden, match="immutable"):
        article.save()


@pytest.mark.django_db
def test_partial_unique_index_allows_only_one_active_state_per_anchor(alice):
    article = _create(user=alice)
    event = Event.objects.first()
    with connection.cursor() as cursor:
        with pytest.raises(IntegrityError):
            cursor.execute(
                "INSERT INTO tests_articlestate (anchor_id, created_event_id, title, body) VALUES (%s, %s, 'x', '')",
                [article.pk, event.pk],
            )


@pytest.mark.django_db
def test_states_manager_keeps_full_history_while_proxy_reads_active(alice):
    article = _create(title="T", body="B", user=alice)
    event = Event.objects.first()
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO tests_articlestate "
            "(anchor_id, created_event_id, revoked_event_id, title, body) "
            "VALUES (%s, %s, %s, 'old', '')",
            [article.pk, event.pk, event.pk],
        )
    fresh = Article.objects.get(pk=article.pk)
    assert fresh.title == "T"  # the proxy resolves the unrevoked row
    assert fresh.states.count() == 2  # the public manager keeps full history


def test_state_field_clashing_with_anchor_field_raises_at_class_definition():
    def define_clashing_model():
        class Clashing(AuditedModel):
            class State:
                created_event = models.CharField(max_length=10)

    with pytest.raises(TypeError, match="clashes with anchor field 'created_event'"):
        define_clashing_model()


def test_state_field_clashing_with_anchor_attribute_is_rejected():
    def define_clashing_model():
        class Clashing(AuditedModel):
            class State:
                save = models.CharField(max_length=10)

    with pytest.raises(TypeError, match="clashes with an existing anchor attribute"):
        define_clashing_model()


def test_state_foreign_key_is_accepted():
    before = set(apps.all_models["tests"])
    try:

        class WithFk(AuditedModel):
            class State:
                target = models.ForeignKey(Notebook, on_delete=models.PROTECT)

        assert isinstance(WithFk.target, _StateRelationField)
        field = WithFk._state_model._meta.get_field("target")
        assert field.remote_field.on_delete is models.PROTECT
        assert field.remote_field.related_name == "+"
    finally:
        deregister_new_models("tests", before)


def test_state_primary_key_field_is_rejected():
    def define_pk_model():
        class WithPk(AuditedModel):
            class State:
                slug = models.CharField(max_length=10, primary_key=True)

    with pytest.raises(TypeError, match="must not be a primary key"):
        define_pk_model()


def test_state_meta_is_rejected():
    def define_meta_model():
        class WithMeta(AuditedModel):
            class State:
                slug = models.CharField(max_length=10)

                class Meta:
                    ordering = ("slug",)

    with pytest.raises(TypeError, match="must not declare Meta"):
        define_meta_model()


def test_state_inherited_fields_are_rejected():
    class BaseState:
        inherited = models.CharField(max_length=10)

    def define_inheriting_model():
        class Inheriting(AuditedModel):
            class State(BaseState):
                own = models.CharField(max_length=10)

    with pytest.raises(TypeError, match="inherited State fields"):
        define_inheriting_model()


def test_state_on_abstract_base_is_rejected_on_concrete_child():
    class AbstractWithState(AuditedModel):
        class State:
            value = models.CharField(max_length=10)

        class Meta:
            abstract = True

    with pytest.raises(TypeError, match="inherits State"):

        class ConcreteChild(AbstractWithState):
            pass


def test_inherited_and_local_state_is_rejected():
    class AbstractWithState(AuditedModel):
        class State:
            value = models.CharField(max_length=10)

        class Meta:
            abstract = True

    with pytest.raises(TypeError, match="also declares"):

        class ConcreteChild(AbstractWithState):
            class State:
                other = models.CharField(max_length=10)


@pytest.mark.django_db
def test_custom_anchor_field_is_allowed_and_queryable(alice):
    with audit_trail_event(user=alice):
        article = IsbnArticle(isbn="9780000000001")
        article.title = "T"
        article.save()

    fetched = IsbnArticle.objects.get(isbn="9780000000001")
    assert fetched.title == "T"
    assert fetched.isbn == "9780000000001"
    assert {field.name for field in IsbnArticleState._meta.local_fields} == {
        "id",
        "anchor",
        "created_event",
        "revoked_event",
        "title",
    }


def test_short_constraint_name_is_readable():
    assert _one_active_state_constraint_name("tests", "article") == "tests_article_active_uniq"


def test_long_constraint_name_is_clamped():
    before = set(apps.all_models["tests"])
    model_name = "A" * 50
    try:
        model = type(
            model_name,
            (AuditedModel,),
            {
                "__module__": __name__,
                "Meta": type("Meta", (), {"app_label": "tests"}),
                "State": type("State", (), {"value": models.CharField(max_length=10)}),
            },
        )
        constraint = model._state_model._meta.constraints[0]
        assert constraint.name.startswith("tests_")
        assert constraint.name.endswith("_active_uniq")
        assert len(constraint.name) <= 63
    finally:
        deregister_new_models("tests", before)


@pytest.mark.django_db
def test_list_reads_cost_exactly_two_queries(alice):
    with audit_trail_event(user=alice):
        for i in range(3):
            article = Article()
            article.title = f"T{i}"
            article.body = f"B{i}"
            article.save()
    with CaptureQueriesContext(connection) as captured:
        articles = list(Article.objects.all())
        for article in articles:
            assert article.title.startswith("T")
            assert article.body.startswith("B")
    assert len(captured.captured_queries) == 2
