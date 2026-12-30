from django.db import migrations

from ._dispatch_defaults_v2 import seed_defaults


def enable_default_dispatch(apps, schema_editor):
    alias = schema_editor.connection.alias
    seed_defaults(apps, alias, fill_missing=True, enable_existing_rules=True)

    User = apps.get_model("accounts", "User")
    admin = User.objects.using(alias).filter(
        role="admin", is_active=True, approval_status="approved",
    ).order_by("pk").first()
    if admin is None:
        # A switch needs a real manager as its audit actor. Fresh installs have no
        # administrator yet; they can opt in with `seed_fault_categories --enable-auto-dispatch`.
        return

    FaultCategory = apps.get_model("locations", "FaultCategory")
    DispatchRule = apps.get_model("tickets", "DispatchRule")
    DispatchSwitch = apps.get_model("tickets", "DispatchSwitch")
    ruled_category_ids = set(DispatchRule.objects.using(alias).values_list("category_id", flat=True))
    configured_category_ids = set(
        DispatchSwitch.objects.using(alias).values_list("category_id", flat=True)
    )
    for category in FaultCategory.objects.using(alias).filter(
        is_active=True, pk__in=ruled_category_ids,
    ).order_by("pk"):
        if category.pk not in configured_category_ids:
            DispatchSwitch.objects.using(alias).create(
                category_id=category.pk, enabled=True, actor_id=admin.pk,
            )


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0010_student_school_profile"),
        ("tickets", "0014_ticket_details_edited_event"),
    ]

    operations = [
        migrations.RunPython(enable_default_dispatch, migrations.RunPython.noop),
    ]
