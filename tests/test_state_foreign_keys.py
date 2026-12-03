"""ForeignKey fields in a State class: proxy access, visibility, and validation."""

import pytest
from django.db import IntegrityError, models, transaction

from django_audit_trail import AuditTrailError, audit_trail_event, audit_trail_time_travel
from django_audit_trail.models import AuditedModel
from tests.models import Author, Book, BookState, Label, Shelf


def _world(user):
    with audit_trail_event(user=user) as created:
        author = Author()
        author.name = "old"
        author.save()
        book = Book()
        book.title = "Book"
        book.author = author
        book.save()
    return author, book, created


@pytest.mark.django_db
def test_state_fk_round_trip_by_object_and_id(alice):
    author, book, _ = _world(alice)

    assert book.author == author
    assert book.author_id == author.pk
    fetched = Book.objects.get(pk=book.pk)
    assert fetched.author == author
    assert fetched.author_id == author.pk

    with audit_trail_event(user=alice):
        other = Author()
        other.name = "other"
        other.save()
        fetched.author = other
        fetched.save()

    rows = list(BookState.objects.filter(anchor=book).order_by("created_event_id"))
    assert [row.author_id for row in rows] == [author.pk, other.pk]
    assert Book.objects.get(pk=book.pk).author == other

    with audit_trail_event(user=alice):
        fetched.author_id = author.pk
        fetched.save()

    assert Book.objects.get(pk=book.pk).author == author


@pytest.mark.django_db
def test_state_fk_same_value_is_a_noop(alice):
    author, book, _ = _world(alice)
    with audit_trail_event(user=alice):
        book.author = author
        book.save()

    assert BookState.objects.filter(anchor=book).count() == 1


@pytest.mark.django_db
def test_state_fk_time_travel_uses_the_historical_target(alice):
    author, book, created = _world(alice)
    with audit_trail_event(user=alice):
        author.name = "new"
        author.save()

    with audit_trail_time_travel(created):
        past = Book.objects.get(pk=book.pk)
        assert past.author.name == "old"

    assert Book.objects.get(pk=book.pk).author.name == "new"


@pytest.mark.django_db
def test_state_fk_after_travel_is_bound_to_the_context(alice):
    _, book, created = _world(alice)
    with audit_trail_time_travel(created):
        past = Book.objects.get(pk=book.pk)

    with pytest.raises(AuditTrailError, match="loaded in audit context"):
        _ = past.author
    with pytest.raises(AuditTrailError, match="loaded in audit context"):
        _ = past.author_id


@pytest.mark.django_db
def test_state_fk_soft_deleted_target_is_hidden_at_present(alice):
    author, book, created = _world(alice)
    with audit_trail_event(user=alice):
        author.delete()

    with pytest.raises(Author.DoesNotExist):
        _ = Book.objects.get(pk=book.pk).author

    with audit_trail_time_travel(created):
        past = Book.objects.get(pk=book.pk)
        assert past.author.pk == author.pk


@pytest.mark.django_db
def test_state_fk_with_non_audited_target(alice):
    label = Label.objects.create(name="shelf")
    with audit_trail_event(user=alice) as event:
        book = Book()
        book.title = "Book"
        book.owner = label
        book.save()

    assert book.owner == label
    assert book.owner_id == label.pk
    assert BookState.objects.get(anchor=book).owner_id == label.pk
    assert BookState.objects.get(anchor=book).created_event_id == event.pk

    with audit_trail_event(user=alice):
        other = Label.objects.create(name="other")
        book.owner_id = other.pk
        book.save()

    assert Book.objects.get(pk=book.pk).owner == other


@pytest.mark.django_db
def test_state_fk_to_field_round_trip(alice):
    shelf = Shelf.objects.create(code="S1")
    with audit_trail_event(user=alice):
        book = Book()
        book.title = "Book"
        book.shelf = shelf
        book.save()

    assert book.shelf == shelf
    assert book.shelf_id == "S1"
    assert BookState.objects.get(anchor=book).shelf_id == "S1"

    with audit_trail_event(user=alice):
        other = Shelf.objects.create(code="S2")
        book.shelf_id = other.code
        book.save()

    assert Book.objects.get(pk=book.pk).shelf == other


@pytest.mark.django_db
def test_state_fk_target_hard_delete_is_protected(alice):
    shelf = Shelf.objects.create(code="S1")
    with audit_trail_event(user=alice):
        book = Book()
        book.title = "Book"
        book.shelf = shelf
        book.save()

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            shelf.delete()
    assert Shelf.objects.filter(pk=shelf.pk).exists()


@pytest.mark.django_db
def test_state_fk_self_reference(alice):
    with audit_trail_event(user=alice):
        parent = Book()
        parent.title = "parent"
        parent.save()
        child = Book()
        child.title = "child"
        child.parent = parent
        child.save()

    assert Book.objects.get(pk=child.pk).parent == parent


@pytest.mark.django_db
def test_state_fk_refresh_rejects_relation_fields(alice):
    _, book, _ = _world(alice)
    fetched = Book.objects.get(pk=book.pk)

    with pytest.raises(AuditTrailError, match="state fields"):
        fetched.refresh_from_db(fields=["author"])
    with pytest.raises(AuditTrailError, match="state fields"):
        fetched.refresh_from_db(fields=["author_id"])


def test_state_fk_has_no_reverse_accessor():
    assert not hasattr(Author, "bookstate_set")


def _define_state_model(name, field):
    return type(
        name,
        (AuditedModel,),
        {
            "__module__": __name__,
            "Meta": type("Meta", (), {"app_label": "tests"}),
            "State": type("State", (), {"relation": field}),
        },
    )


def test_state_fk_rejects_unsafe_declarations():
    with pytest.raises(TypeError, match="PROTECT"):
        _define_state_model(
            "CascadeRelation",
            models.ForeignKey(Author, on_delete=models.CASCADE),
        )
    with pytest.raises(TypeError, match="OneToOneField"):
        _define_state_model(
            "OneToOneRelation",
            models.OneToOneField(Author, on_delete=models.PROTECT),
        )
    with pytest.raises(TypeError, match="ManyToManyField"):
        _define_state_model(
            "ManyToManyRelation",
            models.ManyToManyField(Author),
        )
    with pytest.raises(TypeError, match="unique"):
        _define_state_model(
            "UniqueRelation",
            models.ForeignKey(Author, on_delete=models.PROTECT, unique=True),
        )
    with pytest.raises(TypeError, match="reverse relation"):
        _define_state_model(
            "ReverseRelation",
            models.ForeignKey(Author, on_delete=models.PROTECT, related_name="books"),
        )
    with pytest.raises(TypeError, match="reference the anchor explicitly"):
        _define_state_model(
            "SelfRelation",
            models.ForeignKey("self", on_delete=models.PROTECT),
        )
