# django-audit-trail

Transparent audit trail for Django models: queryable history, time-travel queries, and an append-only ORM-guarded timeline.

## How this was built

This project is not a one-shot AI-generated experiment.
It is the result of distilling more than five prototypes built over the past six months.
Development was AI-assisted, with human direction and review at every step,
and the current version was finalized during SUSE Hackweek in December 2026.

The original idea was inspired by the database design of the Koji build service.

## AI-assisted contributions

- We aim to maintain this project ourselves, with the support of our community.
- You are 100% responsible for every line of code you submit, regardless of how it was produced.
- Don't fix problems you don't have.
- Don't submit code you don't understand.
- We value thoughtful bug reports with clear reproducers over AI-generated, speculative patches.

## How it works

Each audited object is stored in two linked parts:

- **Anchor** — the stable identity row.
  It keeps the primary key, the audit event links (`created_event`, `revoked_event`),
  and immutable application fields such as `isbn`.
  It is not versioned and must not hold mutable data.
- **State** — a nested class whose fields are versioned.
  The library creates a companion table for them, such as `ArticleState`.

A State row is a complete snapshot of the object at one point in time.
Creating an object inserts its first State row.
Each update revokes the previous active State row and inserts a new active one.
A save with no changes does not create a new State row.
The database ensures that each anchor has at most one active State row.

The anchor cannot be hard-deleted through the library.
`delete()` records a revocation event and hides the object from `objects`.
The anchor and all State rows remain available through `all_objects`.

Every create, update, link change, or delete runs inside an `audit_trail_event()` context.
That context creates an `Event` row recording the who, when, where, and why: user, timestamp, request id, and comment.
The Event primary key defines timeline order; the timestamp is advisory.

Time travel reads the data as of a past Event, or as of a datetime resolved to one.
It uses the Event order and the stored revocation markers to determine which State row was active at that point.

## Requirements

- Python 3.12 or newer
- Django 5.2 to 6.1
- PostgreSQL

Other database backends are not supported because the library relies on PostgreSQL row
locking and partial unique indexes.

## Installation

Install the package and add it to `INSTALLED_APPS`:

```text
INSTALLED_APPS = [
    ...
    "django_audit_trail",
]
```

Migrations are not shipped yet.
Once the project is officially stable, they will be generated and shipped with the package.
Until then, generate them in the consuming project:

```bash
python manage.py makemigrations django_audit_trail
python manage.py migrate
```

## Basic model

Inherit from `AuditedModel` and put the versioned fields in a nested `State` class:

```python
from django.db import models
from django_audit_trail import AuditedModel


class Article(AuditedModel):
    isbn = models.CharField(max_length=13, blank=True, null=True, unique=True)

    class State:
        title = models.CharField(max_length=200)
        body = models.TextField()
```

The database table for `Article` is the **anchor**. It holds identity and lifecycle data.
The versioned values live in a generated companion table, `ArticleState`.

Custom anchor fields are immutable: they are written on create and cannot be changed
afterward. The `revoked_event` lifecycle field is the exception and is updated by `delete()`.
Put any mutable data in `State`.

## Writing data

All audited writes must happen inside an event context:

```python
from django_audit_trail import audit_trail_event


with audit_trail_event(user=request.user, comment="first draft"):
    article = Article()
    article.title = "Hello"
    article.body = "World"
    article.save()
```

The context creates an `Event`, starts a transaction, and assigns the event to the write.
If the block fails, the event and the writes roll back together.

Updates work the same way. Each changed save creates a new State row.
A save with no changes does not create a new version.

An optional `user`, `http_request_id`, and `comment` describe who made the change, where it came from, and why.

## Reading data

- `Article.objects` returns active objects.
- `Article.all_objects` also returns soft-deleted objects.
- `article.states` returns the full version history.

State fields can be read directly:

```python
article.title
article.body
```

## Soft delete

`article.delete()` does not remove the row. It records a revocation event on the anchor.
The object disappears from `Article.objects`, but remains available through
`Article.all_objects`, and its history stays readable.

There is no restore/undelete feature in this version.

## Time travel

Use `audit_trail_time_travel()` to read data at a past event or datetime:

```python
from django_audit_trail import audit_trail_time_travel


with audit_trail_time_travel(event):
    past = Article.objects.get(pk=article.pk)
    print(past.title)
```

The view is read-only.
State fields, State foreign keys, and audited many-to-many relations are bound to the travel context.
Accessing them after the context exits raises an error.
Anchor fields remain readable.

## Relationships

### Foreign keys in `State`

A `State` field may be a `ForeignKey`.
It must use `on_delete=models.PROTECT`.
The relation is versioned with the rest of the state.

Only `ForeignKey` is supported in `State`.
`OneToOneField`, `ManyToManyField`, unique relations, and custom reverse names are rejected.

### Many-to-many

A many-to-many relation that touches an audited model must use
an explicit through model that also inherits from `AuditedModel`.
Links are ordinary audited rows: create one to link, soft-delete it to unlink.
Bulk mutation methods such as `.add()`, `.remove()`, and `.clear()` are refused.

## Concurrency

Writes to the same object are serialized with a row lock on its anchor.

A save writes the state the caller actually read.
If another writer committed a newer state first,
the save is rejected as stale instead of merging changes silently.
A late event that predates the current state is also rejected.

## Safety boundaries

The library refuses common ways to bypass the audit trail:

- queryset `update()`, `delete()`, and `bulk_*`
- `values()`, `values_list()`, `raw()`, `defer()`, and `only()`
- direct writes to State rows
- unsupported `save()` or `delete()` arguments
- writes to a non-default database

Raw SQL and some internal Django APIs can still bypass these checks.
The library is not cryptographically tamper-evident; protect database access with grants and backups.

## What is out of scope

- multi-database writes
- Django admin integration
- cascading soft deletes
- restore/undelete
- tamper-evident hashing or signatures
- SQLite and other database backends

## Tests

The test suite runs against a real PostgreSQL database:

```bash
make lint
make test
```
