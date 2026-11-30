import os

import pytest
from django.contrib.auth import get_user_model


def pytest_configure(config):
    """Allow overriding the host-specific PostgreSQL binary path from the environment."""
    override = os.environ.get("POSTGRESQL_EXEC")
    if override and hasattr(config.option, "postgresql_exec"):
        config.option.postgresql_exec = override


@pytest.fixture(scope="session")
def django_db_modify_db_settings(postgresql_proc):
    """Point Django at the ephemeral pytest-postgresql cluster and generate migrations.

    Migrations are intentionally not committed; the test session generates them locally.
    """
    from unittest.mock import patch

    from django.apps import apps
    from django.conf import settings
    from django.core.management import call_command

    # makemigrations checks applied migrations against a database; the test
    # database does not exist yet, and we only need the generated files.
    labels = [label for label in ("django_audit_trail", "tests") if apps.is_installed(label)]
    with patch("django.db.migrations.loader.MigrationLoader.check_consistent_history"):
        call_command("makemigrations", *labels, interactive=False, verbosity=0)

    settings.DATABASES["default"].update(
        {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": postgresql_proc.dbname,
            "USER": postgresql_proc.user,
            "PASSWORD": postgresql_proc.password,
            "HOST": postgresql_proc.host,
            "PORT": postgresql_proc.port,
        }
    )


@pytest.fixture(scope="session", autouse=True)
def close_db_connections_at_teardown(django_db_setup, postgresql_proc):
    """Terminate leftover database sessions before the test DB is dropped.

    Without this, pytest-postgresql fails to drop the ephemeral database with
    'database is being accessed by other users'. Connections opened on worker
    threads are thread-local and cannot be closed from the main thread, so any
    session still attached to the cluster is terminated server-side via the
    maintenance database.

    Depending on `django_db_setup` orders this fixture's teardown BEFORE the
    test database is dropped: session fixtures finalize last-in-first-out, so
    without the dependency the cleanup would run only after the drop attempt
    had already failed.
    """
    yield
    from django.db import connections

    connections.close_all()

    import psycopg

    admin_conn = psycopg.connect(
        host=postgresql_proc.host,
        port=postgresql_proc.port,
        user=postgresql_proc.user,
        password=postgresql_proc.password,
        dbname=postgresql_proc.maintenance_dbname,
        connect_timeout=5,
    )
    try:
        with admin_conn.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                [postgresql_proc.dbname],
            )
    finally:
        admin_conn.close()


@pytest.fixture
def alice(db):
    User = get_user_model()
    return User.objects.create_user(username="alice", email="alice@example.com")


@pytest.fixture
def bob(db):
    User = get_user_model()
    return User.objects.create_user(username="bob", email="bob@example.com")
