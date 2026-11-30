"""Migrations are generated locally; model state stays in sync with them."""

import io

import pytest
from django.core.management import call_command
from django.db.migrations.loader import MigrationLoader


def _load_disk_migrations():
    return MigrationLoader(None, ignore_no_migrations=True).disk_migrations


def test_initial_migration_is_generated_locally():
    """The test session generates the Event migration before creating the database."""
    migration = _load_disk_migrations()[("django_audit_trail", "0001_initial")]
    assert migration.initial is True

    create_ops = [op for op in migration.operations if op.__class__.__name__ == "CreateModel"]
    assert [op.name for op in create_ops] == ["Event"]
    assert {name for name, _ in create_ops[0].fields} == {
        "id",
        "timestamp",
        "user",
        "comment",
        "http_request_id",
    }


@pytest.mark.django_db
def test_no_pending_model_changes():
    out = io.StringIO()
    try:
        call_command("makemigrations", "--check", "--dry-run", stdout=out)
    except SystemExit as exc:  # pragma: no cover - only on regression
        raise AssertionError(f"Pending model changes detected: {out.getvalue()}") from exc
