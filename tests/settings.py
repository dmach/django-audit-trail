SECRET_KEY = "dummy-secret-key-for-testing"  # test-only
DEBUG = False

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django_audit_trail",
    "tests",
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        # Filled in by tests/conftest.py with the ephemeral pytest-postgresql cluster.
        "NAME": "",
    }
}

USE_TZ = True
