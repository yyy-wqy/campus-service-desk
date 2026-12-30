"""Isolated, real two-session browser validation and backup/restore drill.

Run: python -m tools.validation.chat --browser-path <msedge.exe>
Requires requirements-validation.txt. Never uses the working application database.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import logging
import math
import os
from pathlib import Path
import platform
import secrets
import socket
import subprocess
import sys
import time
from urllib.request import urlopen


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser-path", default=r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    parser.add_argument("--verify-restored", type=Path)
    args = parser.parse_args()
    os.environ.setdefault("VALIDATION_ROOT", str(Path(".runtime/validation") / time.strftime("run-chat-%Y%m%d-%H%M%S")))
    os.environ["VALIDATION_ROOT"] = str(Path(os.environ["VALIDATION_ROOT"]).resolve())
    os.environ["DJANGO_SETTINGS_MODULE"] = "tools.validation.settings"
    os.environ["DJANGO_ALLOWED_HOSTS"] = "127.0.0.1,localhost,testserver,campus-chat.test"
    import django
    django.setup()
    from django.conf import settings
    from django.core.exceptions import PermissionDenied
    from django.core.management import call_command
    from django.db import connection, close_old_connections
    from django.utils import timezone
    from accounts.models import User, MaintenanceApplication
    from chat.models import ChatMessage
    from notifications.models import Notification, NotificationEvent
    from chat.services import read_messages
    from core.backups import create_backup, restore_backup
    from core.operational_logging import DailyJSONHandler
    from core.private_files import private_directory
    from locations.models import Building, FaultCategory, MaintenanceDepartment
    from tickets.cancellations import submit_cancellation, review_cancellation
    from tickets.models import Ticket
    from tickets.repair_services import start_repair, submit_repair_result, confirm_repair_result
    from tickets.services import create_ticket, accept_and_assign_ticket
    from tickets.transfer_services import transfer_ticket

    if args.verify_restored:
        fixture = json.loads(args.verify_restored.read_text(encoding="utf-8"))
        assert ChatMessage.objects.count() == fixture["message_count"]
        assert NotificationEvent.objects.filter(kind="chat").count() == fixture["message_count"]
        assert Notification.objects.filter(event__kind="chat").count() == fixture["message_count"]
        assert ChatMessage.objects.filter(content=fixture["first_message"]).exists()
        reporter = User.objects.get(username="chat-student")
        worker = User.objects.get(username="chat-worker-new")
        old = User.objects.get(username="chat-worker")
        for actor in (reporter, worker):
            history = read_messages(ticket_id=fixture["ticket"], actor=actor)
            assert len(history["messages"]) == fixture["message_count"]
            assert history["can_send"] is False
        try:
            read_messages(ticket_id=fixture["ticket"], actor=old)
        except PermissionDenied:
            pass
        else:
            raise AssertionError("Restored assignment permissions are incorrect")
        print("Restored chat history, notification events and permissions verified")
        return

    root = private_directory(settings.VALIDATION_ROOT)
    if Path(settings.DATABASES["default"]["NAME"]).exists():
        raise ValueError("Choose a fresh VALIDATION_ROOT run-* directory")
    call_command("migrate", interactive=False, verbosity=0)
    password = secrets.token_urlsafe(24)
    users = {}
    for index, (name, role) in enumerate((("student", "student"), ("worker", "maintenance"),
                                         ("worker-new", "maintenance"), ("admin", "admin"))):
        user = User.objects.create_user(username=f"chat-{name}", password=password, role=role,
                                        approval_status="approved", phone=f"1390000000{index}",
                                        real_name={"student": "林同学", "worker": "张师傅", "worker-new": "陈师傅", "admin": "管理员"}[name])
        users[name] = user
        if role == "maintenance":
            MaintenanceApplication.objects.create(worker=user, status="approved")
    building = Building.objects.create(name="聊天验收楼", building_type="teach")
    department = MaintenanceDepartment.objects.create(name="聊天验收维修部门")
    department.members.add(users["worker"], users["worker-new"])
    category = FaultCategory.objects.create(name="聊天验收灯具", suggested_department=department)
    ticket = create_ticket(reporter=users["student"], building=building, fault_category=category,
                           title="教学楼 A101 教室灯具闪烁", description="灯具损坏", location_kind="room", room_number="A101")
    ticket = accept_and_assign_ticket(ticket=ticket, actor=users["admin"], worker=users["worker"])
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    base = f"http://campus-chat.test:{port}"
    result = {"platform": platform.platform(), "date": timezone.localdate().isoformat(), "transport": "HTTP short polling, 1000ms",
              "network": "non-secure HTTP campus-chat.test mapped to loopback, headless pages with background timer throttling disabled", "samples_ms": [], "checks": []}
    def db_call(action):
        # Playwright's sync API runs an asyncio loop on this thread. Keep ORM
        # work on its own synchronous thread, without disabling Django guards.
        def call():
            close_old_connections()
            try:
                return action()
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(call).result()
    log = (root / "server.log").open("w", encoding="utf-8")
    server = subprocess.Popen([sys.executable, "manage.py", "runserver", f"127.0.0.1:{port}", "--noreload", "--insecure"],
                              stdout=log, stderr=subprocess.STDOUT, env=os.environ.copy(),
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        for attempt in range(100):
            try:
                with urlopen(f"http://127.0.0.1:{port}/accounts/login/", timeout=1):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            raise RuntimeError("Validation server did not start; inspect server.log")
        from playwright.sync_api import sync_playwright, expect
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=args.browser_path, headless=True,
                                         args=["--disable-background-timer-throttling", "--disable-renderer-backgrounding",
                                               "--host-resolver-rules=MAP campus-chat.test 127.0.0.1", "--no-proxy-server"])
            result["browser"] = browser.version
            contexts = [browser.new_context(viewport={"width": 1366, "height": 1000}) for _ in range(3)]
            student, worker, new_worker = [c.new_page() for c in contexts]
            def login(page, name):
                page.goto(base + "/accounts/login/")
                page.locator('[name="username"]').fill(f"chat-{name}")
                page.locator('[name="password"]').fill(password)
                page.locator('form.login-form button[type="submit"]').click()
                page.wait_for_url("**/session/*/")
                page.goto(f"{base}/tickets/{ticket.pk}/")
                expect(page.locator("#chat-dialog")).not_to_be_visible()
                page.locator("#chat-open").click()
                expect(page.locator("#chat-dialog")).to_be_visible()
                expect(page.locator("#chat-content")).to_be_enabled()
            login(student, "student")
            login(worker, "worker")
            expect(student.locator("#chat-peer-name")).to_have_text("张师傅")
            expect(worker.locator("#chat-peer-name")).to_have_text("林同学")
            expect(student.locator("#chat-empty")).to_be_visible()
            student.locator("#chat-content").fill("关闭窗口后保留的草稿")
            student.keyboard.press("Escape")
            expect(student.locator("#chat-dialog")).not_to_be_visible()
            expect(student.locator("#chat-open")).to_be_focused()
            student.locator("#chat-open").click()
            expect(student.locator("#chat-content")).to_have_value("关闭窗口后保留的草稿")
            student.locator("#chat-content").fill("")
            result["checks"].append("dialog opens from ticket; correct counterpart on both sides; Escape restores focus and keeps draft")
            assert student.evaluate("!window.isSecureContext && typeof crypto.randomUUID === 'undefined'")
            student.evaluate("() => { window.originalChatId = window.createChatMessageId; window.createChatMessageId = () => { throw new Error('随机数测试失败'); }; }")
            student.locator("#chat-content").fill("消息标识失败保留草稿")
            student.locator("#chat-send").click()
            expect(student.locator("#chat-status")).to_contain_text("发送未开始，草稿已保留")
            expect(student.locator("#chat-content")).to_have_value("消息标识失败保留草稿")
            student.evaluate("() => { window.createChatMessageId = window.originalChatId; }")
            student.locator("#chat-content").fill("")
            result["checks"].append("actual non-secure HTTP has no crypto.randomUUID; ID failure retains draft; secure random fallback sends successfully")
            # Delay between samples shifts send times across polling phases.
            for index in range(40):
                sender, receiver = (student, worker) if index % 2 == 0 else (worker, student)
                examples = {
                    34: "师傅您好，A101 教室靠窗的灯一直在闪，已经关掉了。",
                    35: "你好，已收到。先保持关闭，我下午 3 点左右过来检查。",
                    36: "好的，下午教室没有课，直接过来就可以。",
                    37: "麻烦确认一下，是第一排还是第二排的灯？",
                    38: "第二排，靠窗的那盏。谢谢师傅！",
                    39: "明白，我会带上备用灯管，到门口后在这里联系你。",
                }
                content = examples.get(index, f"端到端样本-{index:02d}")
                if index == 1:
                    student.locator("#chat-close").click()
                sender.locator("#chat-content").fill(content)
                if index == 0:
                    sender.locator("#chat-content").dispatch_event("keydown", {"key": "Enter", "isComposing": True, "keyCode": 229})
                    assert db_call(lambda: ChatMessage.objects.count()) == 0
                start = time.perf_counter()
                with sender.expect_response(lambda r: r.request.method == "POST" and "/messages/" in r.url) as sent:
                    if index == 0:
                        sender.locator("#chat-content").press("Enter")
                    else:
                        sender.locator("#chat-send").click()
                assert sent.value.status == 201
                if index == 1:
                    expect(student.locator("#chat-unread")).to_be_visible(timeout=5000)
                    student.locator("#chat-open").click()
                    expect(student.locator("#chat-unread")).not_to_be_visible()
                expect(receiver.locator("#chat-messages").get_by_text(content, exact=True)).to_be_visible(timeout=5000)
                expect(sender.locator(".chat-message-own .chat-bubble", has_text=content)).to_be_visible()
                expect(receiver.locator(".chat-message:not(.chat-message-own) .chat-bubble", has_text=content)).to_be_visible()
                result["samples_ms"].append(round((time.perf_counter() - start) * 1000, 2))
                time.sleep(0.037)
            result["p95_ms"] = sorted(result["samples_ms"])[math.ceil(0.95 * len(result["samples_ms"])) - 1]
            assert result["p95_ms"] <= 3000, result
            result["checks"].append("40 bidirectional UI submissions; receiver DOM visible; P95 <= 3000ms")
            result["checks"].append("own and peer bubbles are distinct; IME Enter does not submit; Enter sends; closed dialog shows new-message badge")
            student.locator("#chat-dialog").screenshot(path=str(root / "chat-desktop.png"))
            for width in (320, 375, 390, 768):
                student.set_viewport_size({"width": width, "height": 844})
                assert student.locator("#chat-dialog").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
                expect(student.locator("#chat-send")).to_be_in_viewport()
                expect(student.locator("#chat-close")).to_be_in_viewport()
            student.set_viewport_size({"width": 390, "height": 844})
            student.locator("#chat-messages").evaluate("el => { el.scrollTop = el.scrollHeight; }")
            student.screenshot(path=str(root / "chat-mobile.png"))
            student.set_viewport_size({"width": 1366, "height": 1000})
            result["checks"].append("320, 375, 390 and 768px dialog fits viewport with send and close controls visible")
            # Simulate a committed POST whose response is lost, then retry via UI.
            def lose_response(route):
                if route.request.method == "POST":
                    headers = route.request.all_headers()
                    headers["host"] = f"campus-chat.test:{port}"
                    forwarded = route.fetch(url=route.request.url.replace("campus-chat.test", "127.0.0.1"), headers=headers)
                    assert forwarded.status == 201
                    route.abort("failed")
                else:
                    route.continue_()
            student.route("**/chat/*/messages/", lose_response)
            student.locator("#chat-content").fill("丢失响应重试")
            student.locator("#chat-send").click()
            expect(student.locator("#chat-status")).to_contain_text("草稿已保留")
            expect(student.locator("#chat-content")).to_have_value("丢失响应重试")
            student.unroute("**/chat/*/messages/", lose_response)
            student.locator("#chat-send").click()
            expect(student.locator("#chat-content")).to_have_value("")
            assert db_call(lambda: ChatMessage.objects.filter(content="丢失响应重试").count()) == 1
            result["checks"].append("lost response retains draft and retries without duplicate")
            xss = "<script>window.chatXss=1</script>"
            student.locator("#chat-content").fill(xss)
            student.locator("#chat-send").click()
            expect(worker.locator("#chat-messages").get_by_text(xss, exact=True)).to_be_visible()
            assert worker.evaluate("window.chatXss === undefined")
            worker.reload()
            worker.locator("#chat-open").click()
            expect(worker.locator("#chat-messages li")).to_have_count(42)
            student.screenshot(path=str(root / "chat.png"), full_page=True)
            result["checks"].append("XSS rendered as text; refresh restores full history")
            ticket = db_call(lambda: transfer_ticket(ticket_id=ticket.pk, actor=users["admin"], worker=users["worker-new"],
                                     reason="浏览器验收换班", version=ticket.repair_version))
            expect(worker.locator("#chat-status")).to_contain_text("权限已失效", timeout=5000)
            expect(worker.locator("#chat-messages li")).to_have_count(0)
            expect(worker.locator("#chat-content")).to_be_disabled()
            login(new_worker, "worker-new")
            expect(new_worker.locator("#chat-messages li")).to_have_count(42)
            expect(student.locator("#chat-peer-name")).to_have_text("陈师傅")
            result["checks"].append("existing old worker session revoked and cleared; new worker sees history")
            application = db_call(lambda: submit_cancellation(ticket=ticket, actor=users["student"]))
            expect(student.locator("#chat-content")).to_be_disabled()
            db_call(lambda: review_cancellation(application=application, actor=users["admin"], decision="rejected", reason="继续维修"))
            expect(student.locator("#chat-content")).to_be_enabled()
            db_call(ticket.refresh_from_db)
            ticket = db_call(lambda: start_repair(ticket_id=ticket.pk, actor=users["worker-new"], version=ticket.repair_version))
            ticket = db_call(lambda: submit_repair_result(ticket_id=ticket.pk, actor=users["worker-new"], version=ticket.repair_version, content="已修复"))
            result_id = db_call(lambda: ticket.repair_results.order_by("-pk").first().pk)
            ticket = db_call(lambda: confirm_repair_result(ticket_id=ticket.pk, actor=users["student"], version=ticket.repair_version,
                                                          result_id=result_id, decision="resolved", reason=""))
            expect(student.locator("#chat-content")).to_be_disabled()
            expect(new_worker.locator("#chat-content")).to_be_disabled()
            result["checks"].append("cancel-pending freezes; rejection reopens; formal completion makes both sessions read-only")
            db_call(lambda: User.objects.filter(pk=users["student"].pk).update(is_active=False))
            expect(student.locator("#chat-messages li")).to_have_count(0, timeout=5000)
            result["checks"].append("disabled account's existing polling session loses history")
            db_call(lambda: User.objects.filter(pk=users["student"].pk).update(is_active=True))
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=15)
        log.close()

    # Retention evidence: synthetic closed ticket and first message aged 330 days.
    aged = timezone.now() - timedelta(days=330)
    Ticket.objects.filter(pk=ticket.pk).update(updated_at=aged)
    with connection.cursor() as cursor:
        cursor.execute("UPDATE chat_chatmessage SET created_at=%s WHERE id=%s", [aged, ChatMessage.objects.first().pk])
    old_log = private_directory(settings.LOG_ROOT) / "application-2000-01-01.jsonl"
    old_log.write_text("old synthetic log", encoding="utf-8")
    DailyJSONHandler("application").emit(logging.LogRecord("operations", logging.INFO, "", 0, "retention_drill", (), None))
    assert not old_log.exists()
    fixture_path = root / "restore-fixture.json"
    fixture_path.write_text(json.dumps({"ticket": ticket.pk, "message_count": ChatMessage.objects.count(),
                                        "first_message": "端到端样本-00"}), encoding="utf-8")
    snapshot = create_backup()
    destination = root.parent / (root.name + "-restored")
    restore_backup(snapshot, destination)
    env = os.environ.copy()
    env["VALIDATION_ROOT"] = str(destination)
    subprocess.run([sys.executable, "-m", "tools.validation.chat", "--verify-restored", str(fixture_path)], env=env, check=True)
    result["checks"].append("330-day-old chat survives log rotation, real backup and isolated restore; permissions and events preserved")
    (root / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"root": str(root), "p95_ms": result["p95_ms"], "samples": len(result["samples_ms"]), "checks": result["checks"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
