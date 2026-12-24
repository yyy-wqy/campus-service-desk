"""Verify legacy chat-event compensation on a fresh isolated database."""
import json
import os
from pathlib import Path
import time
from uuid import uuid4


def main():
    os.environ.setdefault("VALIDATION_ROOT", str(Path(".runtime/validation") / time.strftime("run-chat-upgrade-%Y%m%d-%H%M%S")))
    os.environ["DJANGO_SETTINGS_MODULE"] = "tools.validation.settings"
    import django
    django.setup()
    from django.conf import settings
    from django.core.management import call_command
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    from accounts.models import User, MaintenanceApplication
    from chat.models import ChatMessage, LegacyChatNotificationEvent
    from core.private_files import private_directory
    from locations.models import Building, FaultCategory, MaintenanceDepartment
    from notifications.models import Notification, NotificationEvent
    from tickets.services import create_ticket, accept_and_assign_ticket
    from tickets.transfer_services import transfer_ticket

    root = private_directory(settings.VALIDATION_ROOT)
    if Path(settings.DATABASES["default"]["NAME"]).exists():
        raise ValueError("Choose a fresh validation database")
    for app in ("accounts", "locations", "tickets", "notifications"):
        call_command("migrate", app, interactive=False, verbosity=0)
    call_command("migrate", "chat", "0001_initial", interactive=False, verbosity=0)
    state = MigrationExecutor(connection).loader.project_state([("chat", "0001_initial")])
    Legacy = state.apps.get_model("chat", "ChatNotificationEvent")
    student = User.objects.create(username="upgrade-student", role="student", approval_status="approved", phone="13900001111")
    admin = User.objects.create(username="upgrade-admin", role="admin", approval_status="approved")
    old, new = [User.objects.create(username=name, role="maintenance", approval_status="approved") for name in ("upgrade-old", "upgrade-new")]
    for worker in (old, new):
        MaintenanceApplication.objects.create(worker=worker, status="approved")
    disabled = User.objects.create(username="upgrade-disabled", role="maintenance", approval_status="approved", is_active=False)
    building = Building.objects.create(name="迁移验收楼", building_type="teach")
    department = MaintenanceDepartment.objects.create(name="迁移验收维修部门")
    department.members.add(old, new)
    category = FaultCategory.objects.create(name="迁移验收类别", suggested_department=department)
    ticket = create_ticket(reporter=student, building=building, fault_category=category, title="迁移验收", description="灯具损坏", location_kind="room", room_number="A101")
    ticket = accept_and_assign_ticket(ticket=ticket, actor=admin, worker=old)
    messages = [ChatMessage.objects.create(ticket=ticket, sender=student, content=f"legacy-{i}", client_id=uuid4()) for i in range(3)]
    for message, recipient in zip(messages, (old, old, disabled)):
        Legacy.objects.create(message_id=message.pk, recipient_id=recipient.pk)
    # Simulate a previously delivered canonical event with a frozen recipient.
    event = NotificationEvent.objects.create(event_key=f"chat.chatmessage:{messages[1].pk}", kind="chat", ticket=ticket)
    Notification.objects.create(event=event, recipient=old)
    transfer_ticket(ticket_id=ticket.pk, actor=admin, worker=new, reason="迁移前转派", version=ticket.repair_version)
    call_command("migrate", interactive=False, verbosity=0)
    assert "chat_chatnotificationevent" not in connection.introspection.table_names()
    assert LegacyChatNotificationEvent.objects.count() == 3
    assert ChatMessage.objects.count() == 3
    assert NotificationEvent.objects.filter(kind="chat").count() == 3
    assert Notification.objects.filter(event__kind="chat").count() == 2
    assert set(Notification.objects.filter(event__kind="chat").values_list("recipient_id", flat=True)) == {old.pk}
    # A pre-existing canonical event keeps its original recipient set.
    assert not Notification.objects.filter(event__kind="chat", recipient=new).exists()
    result = {"messages_preserved": 3, "canonical_events": 3, "deliveries": 2,
              "checks": ["original recipients preserved after transfer", "already delivered event not duplicated",
                         "inactive recipient skipped", "legacy rows preserved in read-only archive; no second delivery path"]}
    call_command("migrate", "chat", "0001_initial", interactive=False, verbosity=0)
    state = MigrationExecutor(connection).loader.project_state([("chat", "0001_initial")])
    assert state.apps.get_model("chat", "ChatNotificationEvent").objects.count() == 3
    call_command("migrate", interactive=False, verbosity=0)
    assert Notification.objects.filter(event__kind="chat").count() == 2
    result["checks"].append("schema rollback restores original rows; forward replay does not duplicate deliveries")
    (root / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({"root": str(root), **result}))


if __name__ == "__main__":
    main()
