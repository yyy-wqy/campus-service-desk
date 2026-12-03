from django.db import migrations


def migrate_pending_events(apps, schema_editor):
    """Preserve the originally frozen recipient, never today's assignee.

    Use historical models: deployment migrations must not invoke runtime business
    adapters or depend on a sender still having access to the ticket today.
    """
    Legacy = apps.get_model("chat", "ChatNotificationEvent")
    Event = apps.get_model("notifications", "NotificationEvent")
    Notification = apps.get_model("notifications", "Notification")
    User = apps.get_model("accounts", "User")
    alias = schema_editor.connection.alias
    for old in Legacy.objects.using(alias).select_related("message").iterator():
        message = old.message
        event, created = Event.objects.using(alias).get_or_create(
            event_key=f"chat.chatmessage:{message.pk}",
            defaults={"kind": "chat", "ticket_id": message.ticket_id},
        )
        if created and old.recipient_id != message.sender_id and User.objects.using(alias).filter(pk=old.recipient_id, is_active=True).exists():
            Notification.objects.using(alias).create(event_id=event.pk, recipient_id=old.recipient_id)


class Migration(migrations.Migration):
    dependencies = [
        ("chat", "0001_initial"),
        ("notifications", "0001_initial"),
    ]
    operations = [
        migrations.RunPython(migrate_pending_events, migrations.RunPython.noop),
        migrations.RenameModel(old_name="ChatNotificationEvent", new_name="LegacyChatNotificationEvent"),
    ]
