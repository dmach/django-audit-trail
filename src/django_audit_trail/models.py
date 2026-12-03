"""Models and managers for django_audit_trail.

Models must not be imported before the app registry is ready;
use the lazy ``__getattr__`` exported by the package instead.
"""

from contextvars import ContextVar

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, models
from django.db.backends.utils import names_digest
from django.db.models import Q
from django.db.models.fields.related_descriptors import ManyToManyDescriptor
from django.db.models.signals import class_prepared
from django.dispatch import receiver
from django.utils import timezone
from django.utils.functional import cached_property

from .context import _BEFORE_FIRST_EVENT, get_audit_trail_event, get_time_travel_event
from .exceptions import AuditTrailActionForbidden, AuditTrailError


def _as_of(event, prefix=""):
    """Rows visible at event P: created at or before P and not yet revoked.

    One combined filter on purpose: chained .filter() calls on a repeated
    relation can bind the predicates to different joins, so the result can be
    wrong (for example, a revoked link can appear active). ``prefix`` applies
    the same filter through a relation path, for example "tags__".
    """
    return Q(**{f"{prefix}created_event_id__lte": event.pk}) & (
        Q(**{f"{prefix}revoked_event__isnull": True}) | Q(**{f"{prefix}revoked_event_id__gt": event.pk})
    )


def _visible_at(queryset, travel, prefix=""):
    """Apply the shared visibility rule (see _as_of) to anchors, states and links."""
    if travel is _BEFORE_FIRST_EVENT:
        return queryset.none()
    if travel is None:
        return queryset.filter(**{f"{prefix}revoked_event__isnull": True})
    return queryset.filter(_as_of(travel, prefix=prefix))


# Set while a queryset is fetching rows, so from_db() binds instances to the
# queryset's captured point rather than to whatever context evaluates it.
_NOT_LOADING = object()
_loading_travel = ContextVar("django_audit_trail_loading_travel", default=_NOT_LOADING)


def _travel_point(travel):
    """A stable value for comparing travel points.

    ``None`` means the present, ``("before-first-event",)`` means the point
    before the first event, and ``("event", pk)`` identifies an event.
    """
    if travel is None:
        return None
    if travel is _BEFORE_FIRST_EVENT:
        return ("before-first-event",)
    return ("event", travel.pk)


def _describe_travel(point):
    if point is None:
        return "present"
    if point == ("before-first-event",):
        return "before the first event"
    return f"event {point[1]}"


def _assert_loaded_here(instance):
    loaded = instance.__dict__.get("_loaded_at_travel")
    current = _travel_point(get_time_travel_event())
    if loaded != current:
        raise AuditTrailError(
            f"This {type(instance).__name__} was loaded in audit context "
            f"({_describe_travel(loaded)}) but is being accessed in "
            f"({_describe_travel(current)}). Re-fetch the instance in the current context."
        )


class EventQuerySet(models.QuerySet):
    """Append-only guard: events must never change or disappear."""

    def update(self, **kwargs):
        raise AuditTrailActionForbidden(
            "Updating Event rows via the queryset API",
            reason="events are append-only and must go through the audit trail",
        )

    def delete(self):
        raise AuditTrailActionForbidden(
            "Deleting Event rows via the queryset API",
            reason="events are append-only and must go through the audit trail",
        )

    def bulk_create(self, objs, *args, **kwargs):
        raise AuditTrailActionForbidden(
            "Creating Event rows via bulk_create()",
            reason="bulk creation skips the audit_trail_event() context and the timeline ordering",
            alternative="Create events with Event.objects.create() inside audit_trail_event().",
        )


class Event(models.Model):
    """A point in the audit timeline (one transaction boundary).

    An event records the 5Ws of a change: who (`user`), what (the audited rows
    referencing it), when (`timestamp`), where (`http_request_id`) and why
    (`comment`). The primary key is the ordering basis of the timeline;
    `timestamp` is advisory metadata only. Events are append-only: save() on an
    existing instance and delete() raise, as do the corresponding queryset
    operations.
    """

    timestamp = models.DateTimeField(default=timezone.now, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    comment = models.TextField(null=True, blank=True)
    http_request_id = models.CharField(max_length=255, null=True, blank=True)

    objects = models.Manager.from_queryset(EventQuerySet)()
    # Django internals resolve through the base manager.
    # It must carry the same append-only guards, not a plain Manager that would bypass them.
    base = models.Manager.from_queryset(EventQuerySet)()

    class Meta:
        # Explicit label so django_audit_trail.models stays importable even when the app registry is not ready yet.
        app_label = "django_audit_trail"
        base_manager_name = "base"
        ordering = ("pk",)
        indexes = (
            models.Index(
                fields=["http_request_id"],
                name="django_audit_trail_event_http_request_id_idx",
                # Index only rows that actually carry a request id.
                condition=~Q(http_request_id="") & Q(http_request_id__isnull=False),
            ),
        )

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AuditTrailActionForbidden(
                "Modifying an existing event",
                reason="Event rows are append-only",
                alternative="Create a new Event instead.",
            )
        kwargs["force_insert"] = True
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AuditTrailActionForbidden(
            "Deleting an event",
            reason="Event rows are append-only",
        )

    def __str__(self):
        # Uses user_id (raw PK) so str() never triggers a user query.
        return f"Event {self.id} at {self.timestamp} by user:{self.user_id}"


def _snapshot_anchor_values(instance):
    """Snapshot non-versioned anchor fields of an audited instance."""
    return {
        field.attname: getattr(instance, field.attname)
        for field in instance._meta.local_fields
        if not field.primary_key and field.attname not in {"created_event_id", "revoked_event_id"}
    }


def _state_field_attname(name, field):
    """Return the attribute name a State field will use once it is contributed."""
    return f"{name}_id" if isinstance(field, models.ForeignKey) else name


class _StateField:
    def __init__(self, name):
        self.name = name

    def __get__(self, obj, objtype=None):
        if obj is None:
            # Return the descriptor itself when accessed on the class rather than an instance.
            return self
        # Saved instances are bound to the context their data was loaded in.
        if obj.pk is not None:
            _assert_loaded_here(obj)
        draft = obj.__dict__.get("_pending_state")
        if draft is not None:
            # Read-after-write on a dirty instance must reflect the pending value.
            return getattr(draft, self.name)
        return getattr(obj._current_state, self.name)

    def __set__(self, obj, value):
        if obj.pk is not None:
            _assert_loaded_here(obj)
        setattr(obj._draft_state, self.name, value)


class _StateRelationField:
    """Proxy a State ForeignKey onto the anchor instance.

    ``raw=False`` exposes the related object; ``raw=True`` exposes the raw
    foreign key value (for example ``author_id``). Reads resolve through the
    target's default manager so present visibility and time travel apply.
    """

    def __init__(self, field, *, raw=False):
        self.field = field
        self.raw = raw

    def __get__(self, obj, objtype=None):
        if obj is None:
            # Return the descriptor itself when accessed on the class rather than an instance.
            return self
        if obj.pk is not None:
            _assert_loaded_here(obj)
        state = obj.__dict__.get("_pending_state")
        if state is None:
            state = obj._current_state
        if self.raw:
            return getattr(state, self.field.attname)
        cached = state.__dict__.get(self.field.cache_name)
        if cached is not None:
            return cached
        value = getattr(state, self.field.attname)
        if value is None:
            return None
        lookup = {self.field.target_field.attname: value}
        return self.field.remote_field.model._default_manager.get(**lookup)

    def __set__(self, obj, value):
        if obj.pk is not None:
            _assert_loaded_here(obj)
        state = obj._draft_state
        if self.raw:
            setattr(state, self.field.attname, value)
            state.__dict__.pop(self.field.cache_name, None)
        else:
            setattr(state, self.field.name, value)


def _forbid_state_write(action):
    """Block public writes to a generated state model.

    State rows hold the append-only history and are written only by the audit
    trail itself (through the internal ``save_base`` call in ``AuditedModel``).
    Public ``save()``/``save_base()``/``delete()`` on a state row must raise.
    """

    def _raise(self, *args, **kwargs):
        raise AuditTrailActionForbidden(
            action,
            reason="state rows are written only by the audit trail itself",
            alternative=(
                "Mutate the audited instance with .save() or .delete() inside an audit_trail_event() context."
            ),
        )

    return _raise


class _AuditedQuerySet(models.QuerySet):
    """Block bulk writes and partial rows that would bypass the audit trail.

    The queryset also remembers the travel point it was built at. If it is
    evaluated in a different point in time, it raises instead of silently mixing
    past and present data.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._audit_travel_point = _travel_point(get_time_travel_event())

    def _clone(self):
        clone = super()._clone()
        clone._audit_travel_point = self._audit_travel_point
        return clone

    def _assert_context(self):
        current = _travel_point(get_time_travel_event())
        if current != self._audit_travel_point:
            raise AuditTrailError(
                "This queryset was built in a different audit context than the one it is "
                "being evaluated in. Re-build the queryset inside the current context."
            )

    def _fetch_all(self):
        self._assert_context()
        token = _loading_travel.set(self._audit_travel_point)
        try:
            super()._fetch_all()
        finally:
            _loading_travel.reset(token)

    def iterator(self, *args, **kwargs):
        self._assert_context()
        token = _loading_travel.set(self._audit_travel_point)
        try:
            yield from super().iterator(*args, **kwargs)
        finally:
            _loading_travel.reset(token)

    def count(self):
        self._assert_context()
        return super().count()

    def exists(self):
        self._assert_context()
        return super().exists()

    def aggregate(self, *args, **kwargs):
        self._assert_context()
        return super().aggregate(*args, **kwargs)

    def update(self, **kwargs):
        raise AuditTrailActionForbidden(
            "Updating audited instances via the queryset API",
            reason="queryset updates skip the audit trail's event and history rules",
            alternative="Fetch each instance and call .save() inside an audit_trail_event() context.",
        )

    def delete(self):
        raise AuditTrailActionForbidden(
            "Deleting audited instances via the queryset API",
            reason="queryset deletes remove anchor rows without recording a revocation event",
            alternative="Call .delete() on each instance inside an audit_trail_event() context.",
        )

    def bulk_create(self, objs, *args, **kwargs):
        raise AuditTrailActionForbidden(
            "Creating audited instances via bulk_create()",
            reason="bulk_create skips the audit trail's event and history rules",
            alternative="Create each instance with .save() inside an audit_trail_event() context.",
        )

    def bulk_update(self, objs, *args, **kwargs):
        raise AuditTrailActionForbidden(
            "Updating audited instances via bulk_update()",
            reason="bulk_update skips the audit trail's event and history rules",
            alternative="Update each instance with .save() inside an audit_trail_event() context.",
        )

    def defer(self, *fields):
        raise AuditTrailActionForbidden(
            "Deferring fields of audited instances",
            reason="partial rows are not supported with the split anchor/state schema",
            alternative="Query full rows instead.",
        )

    def only(self, *fields):
        raise AuditTrailActionForbidden(
            "Loading only some fields of audited instances",
            reason="partial rows are not supported with the split anchor/state schema",
            alternative="Query full rows instead.",
        )

    def values(self, *fields, **expressions):
        raise AuditTrailActionForbidden(
            "Reading audited instances via values()",
            reason="the split anchor/state schema cannot project state fields onto anchor columns",
            alternative="Query full instances and read their fields.",
        )

    def values_list(self, *fields, **kwargs):
        raise AuditTrailActionForbidden(
            "Reading audited instances via values_list()",
            reason="the split anchor/state schema cannot project state fields onto anchor columns",
            alternative="Query full instances and read their fields.",
        )

    def raw(self, raw_query, params=(), translations=None, using=None):
        raise AuditTrailActionForbidden(
            "Reading audited instances via raw()",
            reason="raw queries bypass the anchor/state split and the audit context binding",
            alternative="Use the ORM on full instances; raw SQL remains an unsupported escape hatch.",
        )


class _StateQuerySet(models.QuerySet):
    """Guard: state rows hold the append-only audit history."""

    def update(self, **kwargs):
        raise AuditTrailActionForbidden(
            "Updating state rows via the queryset API",
            reason="it would rewrite the audit history",
            alternative="The audit history is append-only; there is no supported mutation path.",
        )

    def delete(self):
        raise AuditTrailActionForbidden(
            "Deleting state rows via the queryset API",
            reason="it would destroy the audit history",
            alternative="The audit history is append-only; there is no supported mutation path.",
        )

    def bulk_create(self, objs, *args, **kwargs):
        raise AuditTrailActionForbidden(
            "Creating state rows via bulk_create()",
            reason="state rows are written only by the audit trail itself",
            alternative="Create the audited instance with .save() inside an audit_trail_event() context.",
        )

    def bulk_update(self, objs, *args, **kwargs):
        raise AuditTrailActionForbidden(
            "Updating state rows via bulk_update()",
            reason="it would rewrite the audit history",
            alternative="The audit history is append-only; there is no supported mutation path.",
        )


class _AuditedBaseManager(models.Manager.from_queryset(_AuditedQuerySet)):
    def get_queryset(self):
        travel = get_time_travel_event()
        qs = super().get_queryset()
        if travel is _BEFORE_FIRST_EVENT:
            return qs.none()

        if not hasattr(self.model, "_state_model"):
            # anchor-only models (e.g. audited through models) have no states
            return qs

        # Populate the state at fetch time. `to_attr` is mandatory:
        # the public `states` related manager must keep returning full history.

        # fmt: off
        return qs.prefetch_related(
            models.Prefetch(
                "states",
                queryset=self.model._readable_states(),
                to_attr="_active_states_prefetch",
            )
        )
        # fmt: on


class _StateBaseManager(models.Manager.from_queryset(_StateQuerySet)):
    pass


class AuditedManager(_AuditedBaseManager):
    def get_queryset(self):
        return _visible_at(super().get_queryset(), get_time_travel_event())


class AllObjectsManager(_AuditedBaseManager):
    def get_queryset(self):
        travel = get_time_travel_event()
        qs = super().get_queryset()
        if travel is _BEFORE_FIRST_EVENT:
            return qs.none()
        if travel is None:
            return qs
        return qs.filter(created_event_id__lte=travel.pk)


class _AuditedM2MManagerMixin:
    """Filter reads and refuse bulk mutations for audited M2M managers.

    The mixin is mixed into the generated related-manager class once, so the
    behaviour is identical whether the relation is read forward, in reverse, or
    via prefetch.
    """

    _MUTATION_METHODS = (
        "add",
        "remove",
        "clear",
        "set",
        "create",
        "get_or_create",
        "update_or_create",
        "_add_items",
        "_remove_items",
        "_clear_base",
    )

    def _restricted_queryset(self, queryset):
        if not hasattr(queryset, "filter"):
            # get_queryset() may return an already-filtered prefetch cache.
            return queryset
        if not issubclass(self.through, AuditedModel):
            # The through table carries no audit metadata; reads cannot be filtered.
            return queryset
        travel = get_time_travel_event()
        if travel is _BEFORE_FIRST_EVENT:
            return queryset.none()
        accessor = self.target_field.remote_field.get_accessor_name()
        if accessor is None:
            raise AuditTrailError(
                "This many-to-many relation's through model has no resolvable related_name on its "
                "foreign keys, so link visibility cannot follow the audit trail. "
                "Declare a related_name on the through model's foreign keys."
            )

        # Only count this instance's own links. Without the filter, a revoked link can
        # slip through: a different active link to the same target also matches the
        # "created before P and not revoked" test.
        source = Q()
        for (local_field, _), value in zip(self.source_field.related_fields, self.related_val):
            source &= Q(**{f"{accessor}__{local_field.name}": value})
        if travel is None:
            return queryset.filter(source & Q(**{f"{accessor}__revoked_event__isnull": True}))
        return queryset.filter(source & _as_of(travel, prefix=f"{accessor}__"))

    def get_queryset(self):
        return self._restricted_queryset(super().get_queryset())

    def get_prefetch_querysets(self, instances, querysets=None):
        result = super().get_prefetch_querysets(instances, querysets=querysets)
        return (self._restricted_queryset(result[0]), *result[1:])

    def _raise_mutation(self, method_name):
        through = self.through
        if issubclass(through, AuditedModel):
            raise AuditTrailActionForbidden(
                f"Calling .{method_name}() on an audited many-to-many relation",
                reason="Django mutates the through table in bulk, outside the audited write path",
                alternative=(
                    f"Manage the {through._meta.object_name} through-model instances explicitly inside an "
                    "'audit_trail_event' context: create them to add links, soft-delete them to remove links."
                ),
            )
        raise AuditTrailActionForbidden(
            f"Calling .{method_name}() on a many-to-many relation of audited model '{type(self.instance).__name__}'",
            reason=(
                "its through table is not audited, so link creation and removal cannot be recorded in the audit trail"
            ),
            alternative="Declare an explicit through model that inherits from AuditedModel (system check audit.E003 names this rule).",
        )

    def add(self, *args, **kwargs):
        self._raise_mutation("add")

    def remove(self, *args, **kwargs):
        self._raise_mutation("remove")

    def clear(self, *args, **kwargs):
        self._raise_mutation("clear")

    def set(self, *args, **kwargs):
        self._raise_mutation("set")

    def create(self, *args, **kwargs):
        self._raise_mutation("create")

    def get_or_create(self, *args, **kwargs):
        self._raise_mutation("get_or_create")

    def update_or_create(self, *args, **kwargs):
        self._raise_mutation("update_or_create")

    def _add_items(self, *args, **kwargs):
        self._raise_mutation("_add_items")

    def _remove_items(self, *args, **kwargs):
        self._raise_mutation("_remove_items")

    def _clear_base(self, *args, **kwargs):
        self._raise_mutation("_clear_base")


class _AuditedM2MDescriptor(ManyToManyDescriptor):
    """M2M accessor for audited models: link visibility follows the audit trail, bulk mutations are refused."""

    @cached_property
    def related_manager_cls(self):
        base = super().related_manager_cls
        return type(f"Audited{base.__name__}", (_AuditedM2MManagerMixin, base), {})

    def __get__(self, instance, owner=None):
        result = super().__get__(instance, owner)
        if instance is not None and isinstance(instance, AuditedModel):
            _assert_loaded_here(instance)
        return result


def _event_fk(**kwargs):
    return models.ForeignKey(Event, on_delete=models.PROTECT, related_name="+", **kwargs)


class AuditedModel(models.Model):
    """An audited model: an immutable anchor row plus versioned State rows.

    Fields declared in the nested `State` class are proxied onto the anchor
    instance; the generated `<Name>State` companion model holds the history.
    """

    created_event = _event_fk()
    revoked_event = _event_fk(null=True, blank=True)

    objects = AuditedManager()
    all_objects = AllObjectsManager()

    class Meta:
        abstract = True
        # Django internals (e.g. refresh_from_db) must see actual rows, not the filtered view.
        base_manager_name = "all_objects"

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

        state_cls = vars(cls).get("State")
        inherited_spec = getattr(cls, "_state_spec", None)
        if state_cls is None:
            if inherited_spec is not None:
                raise TypeError(
                    f"{cls.__name__} inherits State from an abstract audited base; "
                    "declare State on each concrete model."
                )
            return

        if inherited_spec is not None:
            raise TypeError(
                f"{cls.__name__} inherits State from an abstract audited base and also declares "
                "its own State; declare State only on the concrete model."
            )

        if not isinstance(state_cls, type):
            raise TypeError(f"{cls.__name__}.State must be a class.")

        if "Meta" in vars(state_cls):
            raise TypeError(
                f"{cls.__name__}.State must not declare Meta: state rows are versioned copies, "
                "so per-model uniqueness or ordering options are not supported."
            )

        inherited = [
            name
            for base in state_cls.__mro__[1:]
            for name, field in vars(base).items()
            if isinstance(field, models.Field)
        ]
        if inherited:
            raise TypeError(
                f"{cls.__name__}.State must declare its fields directly; inherited State fields "
                f"are not supported: {', '.join(sorted(inherited))}."
            )

        state_fields = {name: field for name, field in vars(state_cls).items() if isinstance(field, models.Field)}
        if not state_fields:
            raise TypeError(f"{cls.__name__}.State must define at least one model field.")

        for name, field in state_fields.items():
            if field.primary_key:
                raise TypeError(
                    f"{cls.__name__}.State field '{name}' must not be a primary key; "
                    "the companion model owns the row identity."
                )
            if field.many_to_many:
                raise TypeError(
                    f"{cls.__name__}.State field '{name}' must not be a ManyToManyField; "
                    "declare many-to-many relations on the anchor with an audited through model."
                )
            if field.one_to_one:
                raise TypeError(
                    f"{cls.__name__}.State field '{name}' must not be a OneToOneField; "
                    "a unique relation cannot repeat once per state version."
                )
            if field.is_relation:
                if not isinstance(field, models.ForeignKey):
                    raise TypeError(
                        f"{cls.__name__}.State field '{name}' must be a ForeignKey or a concrete value field; "
                        "other relation types are not supported."
                    )
                if field.remote_field.model == "self":
                    raise TypeError(
                        f"{cls.__name__}.State field '{name}' must reference the anchor explicitly, "
                        "for example ForeignKey('app.Model', ...); 'self' would resolve to the "
                        "generated State model instead."
                    )
                if field.unique:
                    raise TypeError(
                        f"{cls.__name__}.State field '{name}' must not be unique; "
                        "state rows are versioned copies and values repeat across versions."
                    )
                if field.remote_field.on_delete is not models.PROTECT:
                    raise TypeError(
                        f"{cls.__name__}.State field '{name}' must use on_delete=models.PROTECT; "
                        "other policies could delete or rewrite the state history."
                    )
                related_name = field.remote_field.related_name
                if related_name not in (None, "+"):
                    raise TypeError(
                        f"{cls.__name__}.State field '{name}' must not declare a reverse relation; "
                        "use related_name='+' (or omit it) so State rows are not exposed on the target."
                    )
                if related_name is None:
                    field.remote_field.related_name = "+"

        # The split itself is finalized by the class_prepared receiver below:
        # the companion's anchor FK needs cls._meta, which ModelBase installs only after __init_subclass__ returns.
        cls._state_spec = state_fields

    @classmethod
    def _active_states(cls):
        return cls._state_model.objects.filter(revoked_event__isnull=True)

    @classmethod
    def _readable_states(cls):
        """State rows visible at the current view: the active rows now, or the rows
        that were active at the travelled-to point."""
        return _visible_at(cls._state_model.objects.all(), get_time_travel_event())

    @property
    def _current_state(self):
        state = self.__dict__.get("_state_instance")
        if state is None:
            if self.pk is None:
                return self._draft_state
            prefetched = self.__dict__.get("_active_states_prefetch")
            if prefetched is None:
                prefetched = list(self._readable_states().filter(anchor=self))
            state = self._single_active(prefetched)
            self.__dict__["_state_instance"] = state
            # Store the event id this data was read at.
            # If the object changed since, save() refuses instead of overwriting the newer values.
            self.__dict__["_snapshot_event_id"] = state.created_event_id
        return state

    @property
    def _draft_state(self):
        draft = self.__dict__.get("_pending_state")
        if draft is None:
            draft = self._state_model(anchor=self)
            if self.pk is not None:
                # A draft starts as a full copy of the active state, so untouched fields carry over.
                current = self._current_state
                for attname in self._state_field_attnames:
                    setattr(draft, attname, getattr(current, attname))
            self.__dict__["_pending_state"] = draft
        return draft

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        instance = super().from_db(db, field_names, values, **kwargs)
        # Snapshot anchor identity (primary key and creation event) so save() can reject tampering.
        instance.__dict__["_frozen_pk"] = instance.pk
        instance.__dict__["_frozen_created_event_id"] = instance.created_event_id
        instance.__dict__["_frozen_anchor_values"] = _snapshot_anchor_values(instance)
        # Bind the instance to the context its queryset was built in, not the context that happens to evaluate it.
        loaded = _loading_travel.get()
        if loaded is _NOT_LOADING:
            loaded = _travel_point(get_time_travel_event())
        instance.__dict__["_loaded_at_travel"] = loaded
        return instance

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        """Refresh anchor columns and discard every cached audit value.

        Django only refreshes concrete model fields; state values live in
        descriptors backed by a cached state row. Without this override a
        refresh would leave stale state values (and a stale snapshot) behind.
        """
        state_names = set(getattr(self, "_state_field_names", ())) | set(getattr(self, "_state_field_attnames", ()))
        if fields is not None and set(fields) & state_names:
            requested = ", ".join(sorted(set(fields) & state_names))
            raise AuditTrailError(
                "refresh_from_db() cannot refresh state fields directly "
                f"({requested}); state values live in the versioned history. "
                "Re-fetch the instance instead."
            )
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        for key in (
            "_state_instance",
            "_pending_state",
            "_snapshot_event_id",
            "_loaded_at_travel",
            "_active_states_prefetch",
        ):
            self.__dict__.pop(key, None)
        self.__dict__["_frozen_pk"] = self.pk
        self.__dict__["_frozen_created_event_id"] = self.created_event_id
        self.__dict__["_frozen_anchor_values"] = _snapshot_anchor_values(self)
        self.__dict__["_loaded_at_travel"] = _travel_point(get_time_travel_event())

    def _validate_write_options(self, method, args, kwargs, *, allow_force_insert=False):
        if args:
            raise AuditTrailActionForbidden(
                f"Passing positional arguments to .{method}()",
                reason="audited writes do not support partial or forced write modes",
                alternative=f"Call .{method}() without positional arguments.",
            )

        using = kwargs.pop("using", None)
        loaded_from = getattr(self._state, "db", None)
        if using not in (None, DEFAULT_DB_ALIAS) or (loaded_from is not None and loaded_from != DEFAULT_DB_ALIAS):
            offending = using if using not in (None, DEFAULT_DB_ALIAS) else loaded_from
            raise AuditTrailActionForbidden(
                f"Writing audited instances to database '{offending}'",
                reason=(
                    "multi-database support is not implemented; the anchor, its state rows and "
                    "the event must share one database"
                ),
                alternative=f"Use the default database alias '{DEFAULT_DB_ALIAS}'.",
            )

        force_insert = kwargs.pop("force_insert", False)
        if force_insert and not allow_force_insert:
            raise AuditTrailActionForbidden(
                f"Passing force_insert=True to .{method}()",
                reason="an existing audited instance cannot be inserted again",
                alternative=f"Call .{method}() without force_insert.",
            )

        for name in ("force_update", "keep_parents", "force_save"):
            if kwargs.pop(name, False):
                raise AuditTrailActionForbidden(
                    f"Passing {name}=True to .{method}()",
                    reason="audited writes always commit a full state snapshot",
                    alternative=f"Call .{method}() without {name}.",
                )

        update_fields = kwargs.pop("update_fields", None)
        if update_fields is not None:
            raise AuditTrailActionForbidden(
                f"Passing update_fields to .{method}()",
                reason="a state row is a self-contained snapshot; partial updates are not supported",
                alternative="Assign every changed field and call .save() to commit a full snapshot.",
            )

        if kwargs:
            unsupported = ", ".join(sorted(kwargs))
            raise AuditTrailActionForbidden(
                f"Passing unsupported arguments to .{method}(): {unsupported}",
                reason="the audited write path only accepts the arguments it can honour",
                alternative=f"Call .{method}() without those arguments.",
            )

    def save(self, *args, **kwargs):
        if get_time_travel_event() is not None:
            raise AuditTrailError(
                "Audited instances cannot be modified while viewing a past point in time. "
                "Exit the 'audit_trail_time_travel()' context first."
            )
        _assert_loaded_here(self)
        self._validate_write_options("save", args, kwargs, allow_force_insert=self.pk is None)
        if self.pk is not None:
            self._assert_anchor_immutable()
            if self.revoked_event_id is not None:
                self._raise_deleted_instance()
            event = get_audit_trail_event()
            if not hasattr(self, "_state_model"):
                raise AuditTrailActionForbidden(
                    "Updating an anchor-only audited instance",
                    reason="anchor-only rows are immutable after creation",
                    alternative="Soft-delete this row and create a new one instead.",
                )
            if self.__dict__.get("_pending_state") is not None:
                # Always lock and re-check: a locally equal draft can still be stale.
                self._commit_update_checked(event)
            return
        if self.created_event_id is not None:
            raise AuditTrailActionForbidden(
                "Pre-assigning the creation event of an audited instance",
                reason="the creation event is assigned by the audit trail to keep the history honest",
                alternative="Leave created_event unset and save inside an audit_trail_event() context.",
            )
        if self.revoked_event_id is not None:
            raise AuditTrailActionForbidden(
                "Pre-assigning the revocation event of an audited instance",
                reason="the revocation event is assigned by the audit trail to keep the history honest",
                alternative="Leave revoked_event unset and call .delete() inside an audit_trail_event() context.",
            )
        event = get_audit_trail_event()
        self.created_event = event
        kwargs["force_insert"] = True
        # Bypass AuditedModel.save_base(): this is the audited create path itself.
        super().save_base(*args, **kwargs)

        # Freeze the identity now: if the state-row insert below fails,
        # the next save() would otherwise trip the primary key tamper guard.
        self.__dict__["_frozen_pk"] = self.pk
        self.__dict__["_frozen_created_event_id"] = self.created_event_id
        self.__dict__["_frozen_anchor_values"] = _snapshot_anchor_values(self)

        if not hasattr(self, "_state_model"):
            # anchor-only model (e.g. an audited through model): no state row to version
            return

        draft = self._draft_state
        draft.created_event = event
        # The draft may have been built before the anchor had a primary key.
        draft.anchor_id = self.pk
        # Bypass the companion's public write guards: this is the audited write itself.
        models.Model.save_base(draft, force_insert=True)
        self.__dict__["_state_instance"] = draft
        del self.__dict__["_pending_state"]
        self.__dict__["_snapshot_event_id"] = event.pk

    def delete(self, *args, **kwargs):
        """Soft-delete: revoke the anchor instead of removing rows.

        This deliberately diverges from Django's ``Model.delete()``: it sends
        no ``pre_delete``/``post_delete`` signals, performs no cascade, and
        leaves the state history untouched.
        """
        if get_time_travel_event() is not None:
            raise AuditTrailError(
                "Audited instances cannot be deleted while viewing a past point in time. "
                "Exit the 'audit_trail_time_travel()' context first."
            )
        _assert_loaded_here(self)
        self._validate_write_options("delete", args, kwargs)
        if self.pk is None:
            raise AuditTrailError("Cannot delete an unsaved object.")
        self._assert_anchor_immutable()
        event = get_audit_trail_event()
        if self.revoked_event_id is not None:
            return 0, {}
        locked = self._locked_anchor()
        if locked.revoked_event_id is not None:
            return 0, {}
        if hasattr(self, "_state_model"):
            current = self._single_active(list(type(self)._active_states().filter(anchor=locked)))
            current_event_id = current.created_event_id
        else:
            current_event_id = locked.created_event_id
        if current_event_id is not None and event.pk < current_event_id:
            raise AuditTrailError(
                f"Delete event {event.pk} predates the current state, "
                f"written at event {current_event_id}. "
                "Re-run this operation in a fresh audit_trail_event() context."
            )
        locked.revoked_event = event
        # Anchor-only revocation: state rows stay untouched so the history of a deleted object remains readable.
        super(AuditedModel, locked).save_base(update_fields=["revoked_event"])
        self.revoked_event = event
        return 1, {type(self): 1}

    def save_base(self, *args, **kwargs):
        raise AuditTrailActionForbidden(
            "Saving audited instances via save_base()",
            reason="it bypasses the audit trail's event and history rules",
            alternative="Use .save() or .delete() inside an audit_trail_event() context.",
        )

    def _locked_anchor(self):
        # Wait for concurrent writers to finish: they serialize on this anchor row.
        # A bare queryset avoids the active-states prefetch that all_objects adds.
        try:
            return models.QuerySet(model=type(self), using=self._state.db).select_for_update().get(pk=self.pk)
        except type(self).DoesNotExist as exc:
            raise AuditTrailError(
                f"State provenance is unknown for {type(self).__name__} {self.pk}: "
                "the anchor row no longer exists. Re-fetch or recreate the instance."
            ) from exc

    def _commit_update_checked(self, event):
        # Under the anchor lock, commit only if the state the draft derives from is still current.
        locked = self._locked_anchor()
        if locked.revoked_event_id is not None:
            self._raise_deleted_instance()
        fresh = self._single_active(list(type(self)._active_states().filter(anchor=locked)))
        snapshot = self.__dict__.get("_snapshot_event_id")
        if snapshot is None:
            raise AuditTrailError(
                "This instance has no recorded read provenance, so its freshness cannot be "
                "checked. Re-fetch it from the database and re-apply your change."
            )
        if fresh.created_event_id > snapshot:
            raise AuditTrailError(
                f"Snapshot is stale: loaded at event {snapshot}, "
                f"anchor now at event {fresh.created_event_id}. "
                "Re-read the instance and re-apply your change."
            )
        # A snapshot *ahead* of the database (e.g. after a rolled-back transaction) is safe to
        # build on: event numbers are allocated in order, so any write made after this load
        # carries a number greater than the snapshot and is caught by the check above.
        if event.pk < fresh.created_event_id:
            raise AuditTrailError(
                f"Write event {event.pk} predates the current state, "
                f"written at event {fresh.created_event_id}. "
                "Re-run this operation in a fresh audit_trail_event() context."
            )
        draft = self.__dict__["_pending_state"]
        if any(getattr(draft, attname) != getattr(fresh, attname) for attname in self._state_field_attnames):
            self._commit_update(event, fresh)

    def _commit_update(self, event, current):
        draft = self.__dict__["_pending_state"]
        current.revoked_event = event
        models.Model.save_base(current, update_fields=["revoked_event"])
        draft.created_event = event
        models.Model.save_base(draft, force_insert=True)
        self.__dict__["_state_instance"] = draft
        del self.__dict__["_pending_state"]
        self.__dict__["_snapshot_event_id"] = event.pk
        # The committed data is current: mark this instance as seen in the present.
        self.__dict__["_loaded_at_travel"] = None

    def _single_active(self, rows):
        if len(rows) != 1:
            raise AuditTrailError(
                f"Expected exactly one active state for {type(self).__name__} {self.pk}, found {len(rows)}."
            )
        return rows[0]

    @staticmethod
    def _raise_deleted_instance():
        raise AuditTrailActionForbidden(
            "Saving a deleted audited instance",
            reason="it was revoked and can no longer be modified",
            alternative="Create a new audited instance instead.",
        )

    def _assert_anchor_immutable(self):
        frozen_pk = self.__dict__.get("_frozen_pk")
        frozen_event_id = self.__dict__.get("_frozen_created_event_id")
        if self.pk != frozen_pk or self.created_event_id != frozen_event_id:
            raise AuditTrailActionForbidden(
                "Modifying the primary key or creation event of an existing audited instance",
                reason="anchor identity is immutable after creation",
                alternative="Create a new audited instance instead.",
            )

        if not hasattr(self, "_state_model"):
            # Anchor-only rows are rejected as a whole by save(); keep that error.
            return

        frozen_anchor = self.__dict__.get("_frozen_anchor_values", {})
        current_anchor = _snapshot_anchor_values(self)
        if current_anchor != frozen_anchor:
            changed = sorted(
                name
                for name in set(current_anchor) | set(frozen_anchor)
                if current_anchor.get(name) != frozen_anchor.get(name)
            )
            raise AuditTrailActionForbidden(
                f"Modifying anchor field(s) {', '.join(changed)} of an existing audited instance",
                reason="anchor fields are immutable after creation",
                alternative="Create a new audited instance instead.",
            )


def _one_active_state_constraint_name(app_label, model_name):
    """Return a readable one-active-state constraint name within PostgreSQL's identifier limit."""
    max_len = 63
    suffix = "_active_uniq"
    full_name = f"{app_label}_{model_name}"
    if len(full_name) + len(suffix) <= max_len:
        return f"{full_name}{suffix}"

    digest = names_digest(full_name, length=4)
    prefix = full_name[: max_len - len(suffix) - len(digest) - 1]
    return f"{prefix}_{digest}{suffix}"


@receiver(class_prepared)
def _split_audited_model(sender, **kwargs):
    state_fields = vars(sender).get("_state_spec")
    if state_fields is None:
        return

    meta = sender._meta

    anchor_names = {"id", "anchor", "created_event", "revoked_event", "states"}
    # Local field lists: get_fields() needs the app registry, which is not ready while models are being imported.
    anchor_names.update(field.name for field in (*meta.local_fields, *meta.local_many_to_many, *meta.private_fields))
    reserved_names = {
        "objects",
        "all_objects",
        "save",
        "save_base",
        "delete",
        "refresh_from_db",
        "pk",
        "_state_model",
        "_state_field_names",
        "_state_field_attnames",
        "_state_instance",
        "_draft_state",
        "_pending_state",
        "_current_state",
        "_snapshot_event_id",
        "_loaded_at_travel",
        "_active_states_prefetch",
        "_frozen_pk",
        "_frozen_created_event_id",
        "_frozen_anchor_values",
    }
    reserved_names.update(dir(models.Model))

    field_attnames = {name: _state_field_attname(name, field) for name, field in state_fields.items()}

    seen_names = {}
    for name in state_fields:
        for candidate in {name, field_attnames[name]}:
            owner = seen_names.setdefault(candidate, name)
            if owner != name:
                raise TypeError(
                    f"{sender.__name__}.State field '{name}' clashes with State field '{owner}' "
                    f"through the attribute '{candidate}'. Rename one of them."
                )
            if candidate in anchor_names:
                raise TypeError(
                    f"{sender.__name__}.State field '{name}' clashes with anchor field '{candidate}'. "
                    "Rename the state field or the anchor field."
                )
            if candidate.startswith("_") or candidate in reserved_names or hasattr(sender, candidate):
                raise TypeError(
                    f"{sender.__name__}.State field '{name}' clashes with an existing anchor attribute "
                    f"'{candidate}'. Rename the state field."
                )

    constraint_name = _one_active_state_constraint_name(meta.app_label, meta.model_name)

    state_model = type(
        f"{sender.__name__}State",
        (models.Model,),
        {
            "__module__": sender.__module__,
            "anchor": models.ForeignKey(sender, on_delete=models.PROTECT, related_name="states"),
            "created_event": _event_fk(),
            "revoked_event": _event_fk(null=True, blank=True),
            **state_fields,
            "objects": _StateBaseManager(),
            "save": _forbid_state_write("Saving a state row directly"),
            "save_base": _forbid_state_write("Saving a state row via save_base()"),
            "delete": _forbid_state_write("Deleting a state row directly"),
            "Meta": type(
                "Meta",
                (),
                {
                    "app_label": meta.app_label,
                    "constraints": [
                        models.UniqueConstraint(
                            fields=["anchor"],
                            condition=Q(revoked_event__isnull=True),
                            name=constraint_name,
                        )
                    ],
                },
            ),
        },
    )
    sender._state_model = state_model
    # Shared by draft materialization and no-op detection.
    sender._state_field_names = tuple(state_fields)
    sender._state_field_attnames = tuple(field_attnames.values())

    # Create accessors to the state fields in the anchor model.
    for name, field in state_fields.items():
        if isinstance(field, models.ForeignKey):
            setattr(sender, name, _StateRelationField(field))
            attname = field_attnames[name]
            if attname != name:
                setattr(sender, attname, _StateRelationField(field, raw=True))
        else:
            setattr(sender, name, _StateField(name))

    # Keep the declared State class as a harmless namespace for introspection.
    # The generated companion model (sender._state_model) owns the actual fields.

    # Delete _state_spec, it only holds temporary state for this function.
    delattr(sender, "_state_spec")


def _install_audited_m2m_descriptor(model):
    for field in model._meta.local_many_to_many:
        target = field.remote_field.model
        if not isinstance(target, type):
            continue  # unresolved forward reference; AppConfig.ready() retries
        touches_audited = issubclass(model, AuditedModel) or (
            not target._meta.proxy and issubclass(target, AuditedModel)
        )
        if not touches_audited:
            continue
        forward = getattr(model, field.name, None)
        if isinstance(forward, ManyToManyDescriptor) and not isinstance(forward, _AuditedM2MDescriptor):
            setattr(model, field.name, _AuditedM2MDescriptor(forward.rel, reverse=forward.reverse))
        accessor = field.remote_field.get_accessor_name()
        if accessor:
            reverse = getattr(target, accessor, None)
            if isinstance(reverse, ManyToManyDescriptor) and not isinstance(reverse, _AuditedM2MDescriptor):
                setattr(target, accessor, _AuditedM2MDescriptor(reverse.rel, reverse=reverse.reverse))


@receiver(class_prepared)
def _install_audited_m2m(sender, **kwargs):
    _install_audited_m2m_descriptor(sender)
