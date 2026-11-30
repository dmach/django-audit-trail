"""System checks for audited model integrity.

Registered with the ``models`` check tag, so they run under ``manage.py check``.
"""

from django.apps import apps
from django.core import checks
from django.db import connection, models

from .models import AuditedModel


@checks.register(checks.Tags.models)
def check_fk_into_audited_models(app_configs=None, **kwargs):
    """audit.E001: FKs into audited models must use on_delete=PROTECT."""
    errors = []
    for app_config in app_configs or apps.get_app_configs():
        for model in app_config.get_models():
            for field in model._meta.local_fields:
                if not isinstance(field, models.ForeignKey):
                    continue
                target = field.related_model
                if (
                    not target._meta.proxy
                    and issubclass(target, AuditedModel)
                    and field.remote_field.on_delete is not models.PROTECT
                ):
                    errors.append(
                        checks.Error(
                            f"'{model.__name__}.{field.name}' points at audited model "
                            f"'{target.__name__}' but does not use on_delete=models.PROTECT; "
                            "another policy could remove or rewrite the audited anchor.",
                            obj=model,
                            id="audit.E001",
                        )
                    )
    return errors


@checks.register(checks.Tags.models)
def check_state_rows_have_no_uniqueness(app_configs=None, **kwargs):
    """audit.E002: State rows are versioned copies and must declare no uniqueness."""
    errors = []
    for app_config in app_configs or apps.get_app_configs():
        for model in app_config.get_models():
            if model._meta.proxy or not issubclass(model, AuditedModel):
                continue
            state = getattr(model, "_state_model", None)
            if state is None:
                continue
            for field in state._meta.local_fields:
                if field.unique and not field.primary_key:
                    errors.append(
                        checks.Error(
                            f"{state.__name__}.{field.name} must not be unique: state rows are "
                            "versioned copies of the same anchor, so values repeat across versions.",
                            obj=state,
                            id="audit.E002",
                        )
                    )
    return errors


@checks.register(checks.Tags.models)
def check_supported_database(app_configs=None, **kwargs):
    """audit.E006: only PostgreSQL is supported (SELECT FOR UPDATE and partial unique indexes)."""
    if connection.vendor != "postgresql":
        return [
            checks.Error(
                f"django_audit_trail requires PostgreSQL; the active backend is "
                f"'{connection.vendor}'. SELECT FOR UPDATE locking and partial unique "
                "indexes are not portable.",
                id="audit.E006",
            )
        ]
    return []


@checks.register(checks.Tags.models)
def check_audited_models_keep_the_base_manager(app_configs=None, **kwargs):
    """audit.E004: audited models must keep base_manager_name='all_objects'."""
    errors = []
    for app_config in app_configs or apps.get_app_configs():
        for model in app_config.get_models():
            if model._meta.proxy or model._meta.abstract:
                continue
            if not issubclass(model, AuditedModel):
                continue
            if model._meta.base_manager_name != "all_objects":
                errors.append(
                    checks.Error(
                        f"'{model.__name__}' must keep base_manager_name='all_objects': Django "
                        "internals (including refresh_from_db) must see revoked rows, not the "
                        "filtered default manager.",
                        hint=(
                            "If you declare Meta, set base_manager_name='all_objects' explicitly "
                            "or subclass the base Meta."
                        ),
                        obj=model,
                        id="audit.E004",
                    )
                )
    return errors


@checks.register(checks.Tags.models)
def check_no_concrete_audited_subclasses(app_configs=None, **kwargs):
    """audit.E005: concrete subclasses of audited models are not supported."""
    errors = []
    for app_config in app_configs or apps.get_app_configs():
        for model in app_config.get_models():
            if model._meta.proxy:
                continue
            for parent in model._meta.parents:
                if parent._meta.abstract or not issubclass(parent, AuditedModel):
                    continue
                errors.append(
                    checks.Error(
                        f"'{model.__name__}' inherits from concrete audited model "
                        f"'{parent.__name__}'. Multi-table inheritance of audited models is not "
                        "supported: the child would share the parent's anchor and state history.",
                        obj=model,
                        id="audit.E005",
                    )
                )
    return errors


@checks.register(checks.Tags.models)
def check_m2m_through_models_are_audited(app_configs=None, **kwargs):
    """audit.E003: M2Ms touching audited models must use an audited through model."""
    errors = []
    for app_config in app_configs or apps.get_app_configs():
        for model in app_config.get_models():
            for field in model._meta.local_many_to_many:
                target = field.remote_field.model
                touches_audited = issubclass(model, AuditedModel) or (
                    not target._meta.proxy and issubclass(target, AuditedModel)
                )
                if not touches_audited:
                    continue
                through = field.remote_field.through
                if not issubclass(through, AuditedModel):
                    errors.append(
                        checks.Error(
                            f"'{model.__name__}.{field.name}' touches audited models but its through "
                            f"model '{through.__name__}' does not inherit from AuditedModel: an "
                            "auto-generated or non-audited through table cannot record link creation "
                            "and removal events. An explicit audited through model is required.",
                            obj=model,
                            id="audit.E003",
                        )
                    )
    return errors
