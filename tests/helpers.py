"""Shared test-only helpers."""

from django.apps import apps


def deregister_models(keys):
    """Remove (app_label, model_name) entries from both registry maps.

    Django 6.1 has no public unregister_model; tests that create dynamic models
    use this to keep ``apps.all_models`` and each ``AppConfig.models`` in sync.
    """
    for label, name in keys:
        apps.all_models[label].pop(name, None)
        apps.get_app_config(label).models.pop(name, None)


def deregister_new_models(app_label, before):
    """Deregister every model registered in ``app_label`` since ``before``."""
    deregister_models({(app_label, name) for name in set(apps.all_models[app_label]) - before})
