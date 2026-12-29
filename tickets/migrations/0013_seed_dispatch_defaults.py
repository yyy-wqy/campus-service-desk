from django.db import migrations

from ._dispatch_defaults_v1 import seed_defaults


def initialize_dispatch(apps, schema_editor):
    seed_defaults(apps, schema_editor.connection.alias, fill_missing=True)


class Migration(migrations.Migration):
    dependencies = [
        ("locations", "0006_campus_place_types"),
        ("tickets", "0012_ai_request_quota"),
    ]

    # Shared configuration may already be in use by tickets or edited by administrators.
    operations = [migrations.RunPython(initialize_dispatch, migrations.RunPython.noop)]
