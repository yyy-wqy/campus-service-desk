"""Check P2 browser data on two new copies. Never migrate the source database."""
import hashlib
import json
import os
import subprocess
import sys
import time

os.environ["DJANGO_SETTINGS_MODULE"] = "tools.validation.settings"
os.environ["DJANGO_ALLOWED_HOSTS"] = "localhost,testserver,127.0.0.1"
import django
django.setup()

from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.test import Client, override_settings
from accounts.models import MaintenanceMaterial, StudentRosterEntry, User
from core.backups import create_backup, digest, restore_backup, verify_backup
from locations.models import FaultCategory, MaintenanceDepartment
from notifications.models import Notification
from tickets.auto_dispatch import latest_switches
from tickets.models import DispatchRecord, DispatchRule, ExportAudit, StatisticsExport, Ticket
from tickets.services import accept_and_assign_ticket, create_ticket
from tickets.transfer_services import transfer_ticket
from tools.validation.dispatch_policy import capture_dispatch_policy, restore_dispatch_policy

ROOT = settings.VALIDATION_ROOT


def snapshot():
    """Compare every stored value including binary CSV, FK and M2M links without publishing them."""
    records = {}
    with connection.cursor() as cursor:
        for table in sorted(connection.introspection.table_names()):
            if not table.startswith(("accounts_", "locations_", "tickets_", "chat_", "notifications_")):
                continue
            cursor.execute("SELECT * FROM " + connection.ops.quote_name(table) + " ORDER BY 1")
            rows = cursor.fetchall()
            records[table] = [len(rows), hashlib.sha256(repr(rows).encode()).hexdigest()]
    return records


def permissions_and_ownership():
    completed = Ticket.objects.filter(status="completed")
    assert completed.count() == StudentRosterEntry.objects.count() == StatisticsExport.objects.count() > 0
    c = Client()
    for ticket in completed:
        reporter, worker = ticket.reporter, ticket.current_assignee
        entry = StudentRosterEntry.objects.get(student_number=reporter.username)
        assert entry.reserved_email == reporter.email and entry.name == reporter.real_name
        assert ticket.department.members.filter(pk=worker.pk).exists()
        assignment = ticket.history.get(event_type="assigned")
        record = ticket.dispatch_records.get(outcome="assigned")
        assert record.snapshot.candidates[0]["id"] == worker.pk == assignment.metadata["assignee_id"]
        assert record.rule_id == assignment.metadata["rule_version"]
        assert Notification.objects.get(event__event_key=f"ticket_history:{assignment.pk}").recipient == worker
        assert ticket.repair_results.count() == 2
        material = MaintenanceMaterial.objects.get(application__worker=worker, qualification_code="v1.electrical")
        assert material.application.reviews.get(result="approved").materials.filter(pk=material.pk).exists()
        path = f"/accounts/materials/{material.pk}/"
        c.force_login(worker)
        response = c.get(path)
        assert response.status_code == 200
        assert hashlib.sha256(b"".join(response.streaming_content)).hexdigest() == material.sha256
        c.force_login(reporter)
        assert c.get(path).status_code == 403
        assert c.get(f"/tickets/{ticket.pk}/").status_code == 200
        assert c.get("/accounts/student-roster/").status_code == 403
    for job in StatisticsExport.objects.all():
        assert ExportAudit.objects.filter(actor=job.owner, action="download", result="ok",
                                          export_id_requested=job.pk).exists()
        path = f"/admin-dashboard/export/{job.pk}/"
        c.force_login(User.objects.get(username="validation-16"))
        assert c.get(path).status_code == 403
        c.force_login(job.owner)
        assert c.get(path).content == bytes(job.payload)
    # Revoke access mid-session on the isolated copy only.
    User.objects.filter(pk=job.owner_id).update(role="teacher")
    assert c.get(path).status_code == 403 and c.get("/tickets/dispatch/").status_code == 403
    User.objects.filter(pk=job.owner_id).update(role="admin")
    return completed.count()


def transfer_and_notifications():
    original = Ticket.objects.filter(status="completed").first()
    manager = User.objects.get(username="validation-15")
    old, new = [User.objects.get(username=f"validation-{i}") for i in (10, 11)]
    target = MaintenanceDepartment.objects.create(name="模拟第二部门")
    target.members.add(new)
    ticket = create_ticket(reporter=original.reporter, building=original.building,
                           fault_category=FaultCategory.objects.get(name="验收灯具"),
                           title="跨部门复核", description="灯具", location_kind="room", room_number="A202")
    ticket = accept_and_assign_ticket(ticket=ticket, actor=manager, worker=old)
    c = Client()
    c.force_login(old)
    link = f"/tickets/{ticket.pk}/"
    assert c.get(link).status_code == 200
    moved = transfer_ticket(ticket_id=ticket.pk, actor=manager, worker=new, department=target,
                            version=ticket.repair_version, reason="跨部门验收")
    assert moved.department == target and c.get(link).status_code == 404
    c.force_login(new)
    assert c.get(link).status_code == 200
    assert Notification.objects.filter(event__kind="assigned", event__ticket=original,
                                       recipient=original.current_assignee).exists()
    return {"in_app_notification": "passed"}


def rollback():
    # Use historical schema and SQL while the current models are incompatible.
    assert not Ticket.objects.filter(status="pending_work", current_assignee=None).exists()
    assert not any(s.enabled for s in latest_switches().values())
    dispatch_policy = capture_dispatch_policy()
    def retained():
        with connection.cursor() as c:
            c.execute("SELECT id, reporter_id, current_assignee_id, status, number FROM tickets_ticket ORDER BY id")
            tickets = c.fetchall()
            c.execute("SELECT id, ticket_id, actor_id, metadata FROM tickets_tickethistory ORDER BY id")
            history = c.fetchall()
            c.execute("SELECT id, application_id, storage_name, sha256 FROM accounts_maintenancematerial ORDER BY id")
            files = c.fetchall()
            for _, _, name, expected in files:
                assert digest(settings.PRIVATE_DOCUMENT_ROOT / name) == expected
        return tickets, history, files
    before = retained()
    targets = [("tickets", "0007"), ("notifications", "0002"), ("accounts", "0006"), ("locations", "0004")]
    for app, version in targets:
        call_command("migrate", app, version, interactive=False, verbosity=0)
    assert before == retained()
    tables = connection.introspection.table_names()
    for table in ("tickets_dispatchrecord", "accounts_studentrosterentry", "tickets_statisticsexport",
                  "notifications_notificationdelivery", "locations_maintenancedepartment"):
        assert table not in tables
    call_command("migrate", interactive=False, verbosity=0)
    assert before == retained() and not DispatchRecord.objects.exists()
    # 0016 intentionally seeds defaults on upgrade. Validate them, then restore
    # the pre-rollback effective policy before declaring the copy usable.
    manager = User.objects.filter(role="admin", is_active=True, approval_status="approved").order_by("pk").first()
    expected_defaults = set(FaultCategory.objects.filter(
        is_active=True, suggested_department__is_active=True,
        pk__in=DispatchRule.objects.values("category_id"),
    ).values_list("pk", flat=True)) if manager is not None else set()
    defaults = latest_switches()
    assert set(defaults) == expected_defaults, "Unexpected default dispatch categories after re-upgrade"
    assert all(s.enabled and s.actor_id == manager.pk for s in defaults.values())
    dispatch_report = restore_dispatch_policy(dispatch_policy)
    assert before == retained() and not DispatchRecord.objects.exists()
    return {"targets": dict(targets), "tickets": len(before[0]), "history": len(before[1]),
            "materials": len(before[2]), "p2_tables_removed": True, "upgraded_again": True,
            "migration_default_switches": len(defaults), "dispatch_policy": dispatch_report}


def main():
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    results = json.loads((ROOT / "browser-results.json").read_text(encoding="utf-8"))
    assert results and all(r["passed"] for r in results)
    before = snapshot()
    assert len(results) == StudentRosterEntry.objects.count()
    source = digest(ROOT / "db.sqlite3")
    backup = create_backup()
    report = {"manifest_files": len(verify_backup(backup)["files"]),
              "row_counts": {name: row[0] for name, row in before.items()}}
    for step in ("restore", "rollback"):
        destination = ROOT.with_name(f"{ROOT.name}-{step}-{time.time_ns()}")
        restore_backup(backup, destination)
        (destination / "expected.json").write_text(json.dumps(before), encoding="utf-8")
        subprocess.run([sys.executable, "-m", "tools.validation.p2_recovery", step],
                       env={**os.environ, "VALIDATION_ROOT": str(destination)}, check=True)
        report[step] = json.loads((destination / "verified.json").read_text(encoding="utf-8"))
        assert digest(ROOT / "db.sqlite3") == source
    report["source_database_unchanged"] = True
    (ROOT / "p2-recovery.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(report["restore"], report["rollback"])


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    else:
        step, = sys.argv[1:]
        if not __debug__ or step not in ("restore", "rollback") or f"-{step}-" not in ROOT.name:
            raise RuntimeError("Only fresh rehearsal copies are allowed")
        assert snapshot() == json.loads((ROOT / "expected.json").read_text(encoding="utf-8"))
        result = {"exact_rows": True}
        if step == "restore":
            result["completed_workflows"] = permissions_and_ownership()
            result["in_app_notifications"] = transfer_and_notifications()
            result["cross_department_access_changed"] = True
        else:
            result.update(rollback())
        (ROOT / "verified.json").write_text(json.dumps(result), encoding="utf-8")
