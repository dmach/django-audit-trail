"""Models and managers for django_audit_trail.

Models must not be imported before the app registry is ready;
use the lazy ``__getattr__`` exported by the package instead.
"""

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, models
from django.db.backends.utils import names_digest
from django.db.models import Q
from django.db.models.signals import class_prepared
from django.dispatch import receiver
from django.utils import timezone

from .context import _BEFORE_FIRST_EVENT, get_audit_trail_event, get_time_travel_event
from .exceptions import AuditTrailActionForbidden, AuditTrailError


def _as_of(event):
    """Rows existing at event P: created at or before P and not yet revoked.

    One combined filter on purpose: chained .filter() calls could bind the
    two predicates to different joins on a multi-valued path.
    """
    return Q(created_event_id__lte=event.pk) & (Q(revoked_event__isnull=True) | Q(revoked_event_id__gt=event.pk))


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
    """Guard: bulk writes and partial rows bypass the audit trail."""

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
        travel = get_time_travel_event()
        if travel is _BEFORE_FIRST_EVENT:
            return super().get_queryset().none()  # nothing exists before the first event
        qs = super().get_queryset()
        if travel is None:
            return qs.filter(revoked_event__isnull=True)
        return qs.filter(_as_of(travel))


class AllObjectsManager(_AuditedBaseManager):
    def get_queryset(self):
        travel = get_time_travel_event()
        if travel is _BEFORE_FIRST_EVENT:
            return super().get_queryset().none()
        qs = super().get_queryset()
        if travel is None:
            return qs
        return qs.filter(created_event_id__lte=travel.pk)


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
        if state_cls is None:
            return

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
            if field.is_relation:
                raise TypeError(
                    f"{cls.__name__}.State field '{name}' must be a concrete value field, not a relation; "
                    "relations on audited models are not supported. Use a non-audited side model instead."
                )

        # The split itself is finalized by the class_prepared receiver below:
        # the companion's anchor FK needs cls._meta, which ModelBase installs only after __init_subclass__ returns.
        cls._state_spec = state_fields

    @classmethod
    def _active_states(cls):
        return cls._state_model.objects.filter(revoked_event__isnull=True)

    @classmethod
    def _readable_states(cls):
        """State rows visible at the viewed point in time: active now, as-of under travel."""
        travel = get_time_travel_event()
        qs = cls._state_model.objects.all()
        if travel is None:
            return qs.filter(revoked_event__isnull=True)
        if travel is _BEFORE_FIRST_EVENT:
            return qs.none()
        return qs.filter(_as_of(travel))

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
                for name in self._state_field_names:
                    setattr(draft, name, getattr(current, name))
            self.__dict__["_pending_state"] = draft
        return draft

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        instance = super().from_db(db, field_names, values, **kwargs)
        # Snapshot anchor identity (primary key and creation event) so save() can reject tampering.
        instance.__dict__["_frozen_pk"] = instance.pk
        instance.__dict__["_frozen_created_event_id"] = instance.created_event_id
        instance.__dict__["_frozen_anchor_values"] = _snapshot_anchor_values(instance)
        # Bind the instance to the context its data was loaded in.
        instance.__dict__["_loaded_at_travel"] = _travel_point(get_time_travel_event())
        return instance

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        """Refresh anchor columns and discard every cached audit value.

        Django only refreshes concrete model fields; state values live in
        descriptors backed by a cached state row. Without this override a
        refresh would leave stale state values (and a stale snapshot) behind.
        """
        state_names = set(getattr(self, "_state_field_names", ()))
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
        if any(getattr(draft, name) != getattr(fresh, name) for name in self._state_field_names):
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

    for name in state_fields:
        if name in anchor_names:
            raise TypeError(
                f"{sender.__name__}.State field '{name}' clashes with anchor field '{name}'. "
                "Rename the state field or the anchor field."
            )
        if name.startswith("_") or name in reserved_names or hasattr(sender, name):
            raise TypeError(
                f"{sender.__name__}.State field '{name}' clashes with an existing anchor attribute. "
                "Rename the state field."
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
                            condition=models.Q(revoked_event__isnull=True),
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

    # Create accessors to the state fields in the anchor model.
    for name in state_fields:
        setattr(sender, name, _StateField(name))

    # Keep the declared State class as a harmless namespace for introspection.
    # The generated companion model (sender._state_model) owns the actual fields.

    # Delete _state_spec, it only holds temporary state for this function.
    delattr(sender, "_state_spec")
