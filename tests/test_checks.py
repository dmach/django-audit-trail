"""System checks: audit.E001 (FK on_delete), E002 (State uniqueness), E003 (audited M2M through),
E004 (base manager), E005 (MTI), E006 (PostgreSQL)."""

from django.apps import apps
from django.core.checks import run_checks
from django.db import models

from django_audit_trail.checks import (
    check_audited_models_keep_the_base_manager,
    check_fk_into_audited_models,
    check_no_concrete_audited_subclasses,
    check_state_rows_have_no_uniqueness,
    check_supported_database,
)
from django_audit_trail.models import AuditedModel
from tests.models import Article


def test_clean_project_has_no_audit_errors():
    # Pin the AppConfig.ready() wiring: without it the checks never register
    # and the finding assertion below would pass vacuously.
    from django.core.checks.registry import registry

    assert check_fk_into_audited_models in registry.registered_checks
    assert check_state_rows_have_no_uniqueness in registry.registered_checks
    assert check_audited_models_keep_the_base_manager in registry.registered_checks
    assert check_no_concrete_audited_subclasses in registry.registered_checks
    assert check_supported_database in registry.registered_checks
    findings = [m for m in run_checks() if m.id.startswith("audit.")]
    assert findings == []


def test_e001_flags_fk_into_audited_model_without_protect():
    _bad = type(
        "CascadeRef",
        (models.Model,),
        {
            "__module__": __name__,
            "link": models.ForeignKey(Article, on_delete=models.CASCADE),
            "Meta": type("Meta", (), {"app_label": "tests"}),
        },
    )
    try:
        findings = check_fk_into_audited_models()
    finally:
        # Django 6.1 has no Apps.unregister_model; drop the entry directly so the
        # app registry stays clean for the rest of the suite (test-only).
        del apps.all_models["tests"]["cascaderef"]
    assert any(f.id == "audit.E001" and "CascadeRef.link" in f.msg and "Article" in f.msg for f in findings)


def test_e002_flags_unique_state_field():
    _bad = type(
        "UniqueSlug",
        (AuditedModel,),
        {
            "__module__": __name__,
            "Meta": type("Meta", (), {"app_label": "tests"}),
            "State": type("State", (), {"slug": models.CharField(max_length=10, unique=True)}),
        },
    )
    try:
        findings = check_state_rows_have_no_uniqueness()
    finally:
        # Django 6.1 has no Apps.unregister_model; drop the entries directly so the
        # app registry stays clean for the rest of the suite (test-only).
        del apps.all_models["tests"]["uniqueslugstate"]
        del apps.all_models["tests"]["uniqueslug"]
    assert any(f.id == "audit.E002" and "UniqueSlugState.slug" in f.msg for f in findings)


def test_e004_flags_a_model_that_loses_the_base_manager():
    before = set(apps.all_models["tests"])
    try:
        type(
            "BadMeta",
            (AuditedModel,),
            {
                "__module__": __name__,
                "Meta": type("Meta", (), {"app_label": "tests", "ordering": ["id"]}),
                "State": type("State", (), {"value": models.CharField(max_length=10)}),
            },
        )
        findings = check_audited_models_keep_the_base_manager()
    finally:
        for name in set(apps.all_models["tests"]) - before:
            del apps.all_models["tests"][name]
    assert any(f.id == "audit.E004" and "BadMeta" in f.msg for f in findings)


def test_e005_flags_a_concrete_audited_subclass():
    before = set(apps.all_models["tests"])
    try:
        type(
            "SpecialArticle",
            (Article,),
            {
                "__module__": __name__,
                "Meta": type("Meta", (), {"app_label": "tests"}),
            },
        )
        findings = check_no_concrete_audited_subclasses()
    finally:
        for name in set(apps.all_models["tests"]) - before:
            del apps.all_models["tests"][name]
    assert any(f.id == "audit.E005" and "SpecialArticle" in f.msg for f in findings)


def test_e006_flags_a_non_postgres_backend():
    from unittest.mock import patch

    with patch("django_audit_trail.checks.connection") as fake_connection:
        fake_connection.vendor = "sqlite"
        findings = check_supported_database()
    assert any(f.id == "audit.E006" and "PostgreSQL" in f.msg for f in findings)
