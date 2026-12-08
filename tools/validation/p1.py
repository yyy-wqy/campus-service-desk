"""Real P1 service/HTTP workflow and isolated all-model recovery drill."""
import argparse, hashlib, io, json, logging, os, platform, subprocess, sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    os.environ["DJANGO_SETTINGS_MODULE"] = "tools.validation.settings"
    import django
    django.setup()
    from django.conf import settings
    from django.core.exceptions import PermissionDenied, ValidationError
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.db import connection
    from django.test import Client, override_settings
    from django.utils import timezone
    from PIL import Image
    from accounts.models import User
    from chat.models import ChatMessage
    from core.backups import create_backup, digest, restore_backup
    from core.operational_logging import DailyJSONHandler
    from core.private_files import private_directory
    from notifications.confirmation_reminders import run_due_reminders
    from notifications.models import ConfirmationReminder, Notification, NotificationEvent
    from tickets.models import Ticket, TicketHistory, TicketPhoto, TicketPhotoAccess, TicketRating, RatingModeration
    from tickets.photo_services import read_photo, require_disposal
    from tickets.rating_services import hide_comment, submit_rating
    from tickets.repair_services import start_repair, submit_repair_result, confirm_repair_result
    from tickets.statistics import ticket_statistics
    from tickets.transfer_services import transfer_ticket
    from uuid import uuid4
    from tools.validation.p1_assertions import recovery_records, verify_recovery, assert_ticket_page

    settings.ALLOWED_HOSTS = [*settings.ALLOWED_HOSTS, "testserver"]
    root = settings.VALIDATION_ROOT
    models = [ChatMessage, TicketHistory, TicketPhoto, TicketPhotoAccess, TicketRating, RatingModeration, ConfirmationReminder, Notification, NotificationEvent]
    if args.verify:
        expected = json.loads((root / "expected.json").read_text())
        assert {m._meta.label: m.objects.count() for m in models} == expected["counts"]
        c = Client()
        verify_recovery(expected, c)
        for key in ("student", "new_worker"):
            c.force_login(User.objects.get(pk=expected[key]))
            assert c.get(f"/chat/{expected['ticket']}/messages/").status_code == 200
            response = c.get(f"/tickets/photos/{expected['photo']}/")
            assert response.status_code == 200
            assert hashlib.sha256(response.content).hexdigest() == expected["photo_hash"]
        c.force_login(User.objects.get(pk=expected["old_worker"]))
        assert c.get(f"/chat/{expected['ticket']}/messages/").status_code == 403
        assert c.get(f"/tickets/photos/{expected['photo']}/").status_code == 404
        assert TicketRating.objects.get(ticket_id=expected["ticket"]).stars == 5
        assert RatingModeration.objects.count() == 1
        assert ConfirmationReminder.objects.count() == 1
        print("All P1 model counts, photo hashes and restored authorization verified")
        return

    from tools.validation.prepare import prepare
    prepare()
    fixture = json.loads((root / "fixture.json").read_text())
    student, old, new, admin = [User.objects.get(username=f"validation-{i}") for i in (0, 10, 11, 15)]
    ticket = Ticket.objects.get(pk=fixture["tickets"][0]["id"])
    checks = []
    c = Client(); c.force_login(student)
    image = io.BytesIO(); Image.new("RGB", (12, 12), "red").save(image, format="PNG")
    assert c.post(f"/tickets/{ticket.pk}/photos/", {"photos":SimpleUploadedFile("现场.png", image.getvalue(), content_type="image/png")}).status_code == 302
    photo = ticket.photos.get()
    key = str(uuid4()); payload = {"content":"联合验收消息", "client_id":key}
    assert c.post(f"/chat/{ticket.pk}/messages/", payload).status_code == 201
    assert c.post(f"/chat/{ticket.pk}/messages/", payload).status_code == 200
    assert ChatMessage.objects.count() == 1
    assert Notification.objects.filter(event__kind="chat").count() == 1
    c.force_login(old); assert c.get(f"/tickets/photos/{photo.pk}/").status_code == 200
    ticket = transfer_ticket(ticket_id=ticket.pk, actor=admin, worker=new, reason="换班", version=ticket.repair_version)
    assert c.get(f"/chat/{ticket.pk}/messages/").status_code == 403
    assert c.get(f"/tickets/photos/{photo.pk}/").status_code == 404
    assert c.get(f"/tickets/{ticket.pk}/").status_code == 404
    ticket = start_repair(ticket_id=ticket.pk, actor=new, version=ticket.repair_version)
    ticket = submit_repair_result(ticket_id=ticket.pk, actor=new, version=ticket.repair_version, content="第一轮维修")
    result = ticket.repair_results.get()
    with patch("django.utils.timezone.now", return_value=result.created_at + timedelta(hours=48)):
        assert run_due_reminders() == (1,0)
        assert run_due_reminders() == (0,0)
    ticket = confirm_repair_result(ticket_id=ticket.pk, actor=student, version=ticket.repair_version, result_id=result.pk, decision="unresolved", reason="仍未解决")
    ticket = submit_repair_result(ticket_id=ticket.pk, actor=new, version=ticket.repair_version, content="第二轮维修")
    result = ticket.repair_results.order_by("-round_number").first()
    ticket = confirm_repair_result(ticket_id=ticket.pk, actor=student, version=ticket.repair_version, result_id=result.pk, decision="resolved")
    c.force_login(student)
    assert c.get(f"/chat/{ticket.pk}/messages/").json()["can_send"] is False
    assert c.post(f"/chat/{ticket.pk}/messages/", {"content":"终态拒绝", "client_id":str(uuid4())}).status_code == 400
    assert c.post(f"/tickets/{ticket.pk}/rating/", {"stars":5,"comment":"验收评语"}).status_code == 302
    assert c.post(f"/tickets/{ticket.pk}/rating/", {"stars":4}).status_code == 400
    hide_comment(ticket_id=ticket.pk, actor=admin, reason="审核隐藏")
    counts = ticket_statistics(); assert counts["total"] == 200 == sum(r["count"] for r in counts["statuses"])
    c.force_login(admin)
    response = c.get("/tickets/manage/", {"status":"completed", "q":ticket.number, "building":ticket.building_name_snapshot, "category":ticket.category_name_snapshot})
    assert response.status_code == 200
    assert_ticket_page(response.content.decode(), expected_ids=[ticket.pk], total=1)
    # Existing pending tickets match the same building/category but not the status.
    assert Ticket.objects.filter(status="pending_work", building_name_snapshot=ticket.building_name_snapshot).exists()
    checks.append("photo HTTP upload -> chat retry/dedup -> transfer revokes old detail/chat/photo -> two repair rounds -> reporter confirmation -> unique rating/moderation -> notifications/statistics/filter")
    # Synthetic time travel is explicit: no claim of waiting twelve real months.
    aged = timezone.now() - timedelta(days=330)
    with connection.cursor() as cursor:
        cursor.execute("UPDATE tickets_tickethistory SET created_at=%s WHERE ticket_id=%s AND to_status='completed'", [aged,ticket.pk])
        cursor.execute("UPDATE chat_chatmessage SET created_at=%s", [aged])
    try: require_disposal(ticket, admin)
    except ValidationError: pass
    else: raise AssertionError("Photo was disposable before twelve months")
    before = {m._meta.label:m.objects.count() for m in models}
    logs = private_directory(settings.LOG_ROOT)
    (logs / "application-2000-01-01.jsonl").write_text("synthetic old log")
    DailyJSONHandler("application").emit(logging.LogRecord("operations",logging.INFO,"",0,"retention",(),None))
    assert not (logs / "application-2000-01-01.jsonl").exists()
    assert before == {m._meta.label:m.objects.count() for m in models}
    expected = {"counts":before,"ticket":ticket.pk,"photo":photo.pk,"photo_hash":photo.sha256,
                "student":student.pk,"old_worker":old.pk,"new_worker":new.pk}
    c.force_login(student)
    expected["records"] = recovery_records()
    expected["chat_response"] = c.get(f"/chat/{ticket.pk}/messages/").json()
    assert len(expected["chat_response"]["messages"]) == 1
    message = ChatMessage.objects.get(ticket=ticket)
    assert expected["chat_response"]["messages"][0]["content"] == "联合验收消息"
    chat_event = NotificationEvent.objects.get(event_key=f"chat.chatmessage:{message.pk}")
    assert chat_event.ticket_id == ticket.pk
    assert list(chat_event.deliveries.values_list("recipient_id", flat=True)) == [old.pk]
    reminder = ConfirmationReminder.objects.select_related("result", "event").get()
    assert (reminder.result.ticket_id, reminder.result.round_number, reminder.sequence) == (ticket.pk, 1, 1)
    assert reminder.event.ticket_id == ticket.pk
    assert list(reminder.event.deliveries.values_list("recipient_id", flat=True)) == [student.pk]
    source_hash = digest(settings.DATABASES["default"]["NAME"])
    snapshot = create_backup(); destination = root.parent / (root.name + "-restored")
    restore_backup(snapshot,destination)
    (destination / "expected.json").write_text(json.dumps(expected),encoding="utf8")
    subprocess.run([sys.executable,"-m","tools.validation.p1","--verify"],env={**os.environ,"VALIDATION_ROOT":str(destination)},check=True)
    assert digest(settings.DATABASES["default"]["NAME"]) == source_hash
    checks.append("330-day closed photo cannot be disposed; chat/photo/audit survive 90-day log rotation; all P1 models/hash/permissions survive isolated backup restore; source DB unchanged")
    report = {"platform":platform.platform(),"python":sys.version,"time":timezone.now().isoformat(),"checks":checks,"counts":before,"source_database_unchanged":True,"semantic_checks":["exact chat HTTP response for reporter/new worker", "message ticket/sender/content/client ID/time", "repair result ticket/worker/round and confirmation", "event ticket/key/kind and every notification recipient", "reminder result/sequence/time/event and original reporter", "combined filter exact ticket IDs and total"]}
    event_ids = {row["id"] for row in expected["records"]["notifications.NotificationEvent"]
                 if row["kind"] in {"chat", "confirmation_reminder"}}
    report["verified_records"] = {
        label: [row for row in rows if (label != "notifications.NotificationEvent" or row["id"] in event_ids)
                and (label != "notifications.Notification" or row["event_id"] in event_ids)]
        for label, rows in expected["records"].items()
    }
    report["verified_chat_response"] = expected["chat_response"]
    (root / "p1-results.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf8")
    print(json.dumps(report,ensure_ascii=False))

if __name__ == "__main__":main()
