"""Real browser form submissions against the isolated delivery database."""
import io
import json
from pathlib import Path
import platform
import re
import sqlite3
import time

from PIL import Image
from playwright.sync_api import sync_playwright


def validate(root, base, executables, categories):
    from django.core import mail
    from django.utils import timezone
    from accounts.test_student_roster import roster_upload
    fixture = json.loads((root / "fixture.json").read_text())
    results = []
    with sync_playwright() as playwright:
        for index, (label, executable) in enumerate(executables.items()):
            record = {"browser": label, "platform": platform.platform(), "checks": [], "started": time.time()}
            category = categories[index]
            browser = None
            try:
                browser = playwright.chromium.launch(executable_path=executable, headless=True)
                record["version"] = browser.version
                contexts = [browser.new_context(viewport={"width": 1366, "height": 900}) for _ in range(4)]
                student, worker, admin, teacher = [context.new_page() for context in contexts]
                for page in (student, worker, admin, teacher): page.set_default_timeout(12000)
                password = fixture["password"]

                def check(name, condition=True):
                    if not condition: raise AssertionError(name)
                    record["checks"].append(name)

                def form(page, selector, fields):
                    target = page.locator(selector)
                    for field, value in fields.items():
                        element = target.locator(f'[name="{field}"]')
                        if element.evaluate("e => e.tagName") == "SELECT": element.select_option(str(value))
                        else: element.fill(str(value))
                    target.locator('button[type="submit"]:not([value="send_code"])').click()
                    page.wait_for_load_state("domcontentloaded")

                def login(page, username):
                    page.goto(base + "/accounts/login/")
                    form(page, "form.login-form", {"username": username, "password": password})
                    check("login:" + username, "/login/" not in page.url)

                def state(ticket, status):
                    with sqlite3.connect(f"{(root / 'db.sqlite3').resolve().as_uri()}?mode=ro", uri=True) as db:
                        row = db.execute("SELECT status,cancellation_pending FROM tickets_ticket WHERE id=?", (ticket,)).fetchone()
                    check("state:" + status, row[0] == status)
                    return row

                def register(page, role, number):
                    username = f"261126{number:06d}" if role == "student" else f"browser-teacher-{number}"
                    page.goto(base + "/accounts/register/")
                    page.locator('[name="role"]').select_option(role)
                    fields = {"real_name": "浏览器验收", "phone": f"138{number:08d}", "password1": password, "password2": password}
                    if role != "maintenance": fields["username"] = username
                    if role == "teacher": fields["department"] = "验收院系"
                    if role == "maintenance": fields["email"] = f"worker-{number}@example.invalid"
                    if role == "student":
                        address = f"student-{number}@example.invalid"
                        roster = roster_upload([(username, fields["real_name"], "模拟学院", "", "", "", address)])
                        admin.goto(base + "/accounts/student-roster/")
                        upload = admin.locator('form[action$="/import/"]')
                        upload.locator('[name="file"]').set_input_files({
                            "name": roster.name, "mimeType": roster.content_type, "buffer": roster.read(),
                        })
                        upload.locator("button").click()
                        check("one roster row imported", "新增 1" in admin.inner_text("body"))
                        for key in ("username", "real_name", "phone", "password1", "password2"):
                            page.locator(f'[name="{key}"]').fill(fields[key])
                        page.locator('button[value="send_code"]').click()
                        page.locator("[data-code-status]").filter(has_text="请核对学号和姓名").wait_for()
                        check("passwords preserved after code request", all(
                            page.locator(f'[name="{key}"]').input_value() == password
                            for key in ("password1", "password2")
                        ))
                        check("scalar fields preserved", page.locator('[name="username"]').input_value() == username
                              and page.locator('[name="real_name"]').input_value() == fields["real_name"]
                              and page.locator('[name="email"]').input_value() == "")
                        check("reserved address private", address not in page.inner_text("body"))
                        messages = [m for m in mail.outbox if m.to == [address]]
                        check("one code to roster address", len(messages) == 1)
                        fields["verification_code"] = re.search(r"[0-9]{6}", messages[0].body)[0]
                    form(page, "form.login-form", fields)
                    if "/login/" not in page.url:
                        invalid = page.locator("input:invalid").evaluate_all("els => els.map(e => e.name)")
                        errors = page.locator(".field-error, .form-alert").all_inner_texts()
                        raise AssertionError((role, invalid, errors))
                    check("register:" + role)
                    if role == "maintenance":
                        username = re.search(r"maint_[0-9a-f]{32}", page.inner_text("body")).group()
                    return username

                login(admin, fixture["users"][15]["username"])
                student_name = register(student, "student", index * 10 + 1)
                worker_name = register(worker, "maintenance", index * 10 + 2)
                teacher_name = register(teacher, "teacher", index * 10 + 3)
                admin.goto(base + "/accounts/reviews/")
                admin.get_by_role("link", name=re.compile(re.escape(teacher_name))).click()
                form(admin, "form.login-form", {"result": "approved"})
                login(teacher, teacher_name)
                login(student, student_name)
                student.goto(base + "/accounts/profile/")
                check("roster name read-only", "以学院名单为准" in student.inner_text("body")
                      and student.locator('[name="real_name"]').count() == 0)
                form(student, "form.login-form", {"phone": f"137{index:08d}"})
                check("profile_updated", "个人资料已更新" in student.inner_text("body"))
                login(worker, worker_name)
                denied = worker.goto(base + "/tickets/tasks/")
                check("unapproved_worker_denied", denied.status == 403)
                worker.goto(base + "/accounts/qualifications/")
                worker.get_by_role("button", name="材料齐全，提交审核").click()
                check("missing_materials_rejected", "每类需要1至3份" in worker.inner_text("body"))
                image = io.BytesIO(); Image.new("RGB", (16, 16), "white").save(image, format="PNG")

                def upload(category):
                    worker.goto(base + "/accounts/qualifications/")
                    target = worker.locator('form[action$="/qualifications/upload/"]')
                    target.locator('[name="category"]').select_option(category)
                    if category == "qualification":
                        target.locator('[name="name"]').fill("验收电工资质")
                        target.locator('[name="direction"]').fill("水电")
                        target.locator('[name="qualification_code"]').select_option("v1.electrical")
                        target.locator('[name="skills"]').fill(categories[index].name)
                        target.locator('[name="issuer"]').fill("模拟机构")
                        target.locator('[name="certificate_number"]').fill(f"SYN-{index}")
                        target.locator('[name="issued_on"]').fill("2025-01-01")
                        target.locator('[name="permanent"]').check()
                    target.locator('[name="attachment"]').set_input_files({"name": "proof.png", "mimeType": "image/png", "buffer": image.getvalue()})
                    target.locator('button[type="submit"]').click()

                for _ in range(3): upload("employment")
                upload("employment")
                check("fourth_material_rejected", "每类最多3份" in worker.inner_text("body"))
                upload("qualification")
                worker.get_by_role("button", name="材料齐全，提交审核").click()
                admin.goto(base + "/accounts/maintenance-reviews/")
                admin.get_by_role("link", name=re.compile(re.escape(worker_name))).click()
                review_url = admin.url
                form(admin, 'form.login-form:not([action])', {"result": "needs_more", "reason": "请补充清晰材料"})
                worker.goto(base + "/accounts/qualifications/")
                check("supplement_login_and_reason", "请补充清晰材料" in worker.inner_text("body"))
                worker.get_by_role("button", name="移出本轮材料（历史保留）").first.click()
                upload("employment")
                worker.get_by_role("button", name="材料齐全，提交审核").click()
                admin.goto(review_url)
                form(admin, 'form.login-form:not([action])', {"result": "approved"})
                check("worker_approved", "已通过" in admin.inner_text("body"))
                admin.goto(base + f"/locations/manage/departments/{fixture['department']}/edit/")
                members = admin.locator('select[name="members"]')
                selected = members.evaluate("select => Array.from(select.selectedOptions, option => option.value)")
                new_member = members.locator("option").filter(has_text=worker_name).get_attribute("value")
                members.select_option([*selected, new_member])
                form(admin, "form.login-form", {})

                def create_ticket():
                    student.goto(base + "/tickets/create/")
                    form(student, "form.ticket-form", {"title": "浏览器闭环验收", "description": "灯具无法点亮",
                         "building": fixture["building"], "fault_category": category.pk,
                         "location_kind": "room", "room_number": "A101"})
                    check("ticket_created", bool(re.search(r"/tickets/\d+/$", student.url)))
                    return int(student.url.rstrip("/").split("/")[-1]), student.url

                def assign(url):
                    admin.goto(url)
                    choice = admin.locator('form[action$="/accept/"] select[name="worker"] option').filter(has_text=worker_name).get_attribute("value")
                    form(admin, 'form[action$="/accept/"]', {"worker": choice})

                ticket, url = create_ticket()
                admin.goto(url)
                form(admin, 'form[action$="/accept/"]', {"worker": ""})
                admin.get_by_role("button", name="人工接管").click()
                admin.get_by_role("button", name="恢复自动排队").click()
                admin.get_by_text("类别开关", exact=True).click()
                check("preview before enabling", "在手 0 单" in admin.inner_text("body"))
                row = admin.locator(".ticket-row").filter(has_text=category.name)
                row.get_by_role("button", name="开启", exact=True).click()
                row.get_by_role("button", name="立即派单").click()
                check("auto dispatch after release", "已自动分派 1 单" in admin.inner_text("body"))
                row.get_by_role("button", name="关闭", exact=True).click()
                worker.goto(url)
                form(worker, 'form[action$="/repair/start/"]', {})
                form(worker, 'form[action$="/repair/progress/"]', {"content": "检查线路"})
                form(worker, 'form[action$="/repair/result/"]', {"content": "第一轮维修结果"})
                state(ticket, "pending_confirmation")
                student.goto(url)
                form(student, 'form[action$="/repair/confirm/"]', {"decision": "unresolved", "reason": "仍未解决"})
                state(ticket, "in_progress")
                worker.goto(url)
                form(worker, 'form[action$="/repair/result/"]', {"content": "第二轮维修结果"})
                student.goto(url)
                form(student, 'form[action$="/repair/confirm/"]', {"decision": "resolved"})
                state(ticket, "completed")
                check("all_rounds_retained", all(t in student.inner_text("body") for t in ["第一轮维修结果", "第二轮维修结果", "仍未解决"]))
                student.goto(base + "/tickets/")
                check("completed ticket in history", student.locator(f'a[href="/tickets/{ticket}/"]').count() == 1)
                day = timezone.localdate().isoformat()
                admin.goto(base + f"/admin-dashboard/?start_date={day}&end_date={day}")
                with admin.expect_download() as download:
                    admin.get_by_role("button", name="导出当前范围 CSV").click()
                csv_text = download.value.path().read_text(encoding="utf-8-sig")
                check("CSV group and privacy", category.name in csv_text and
                      all(value not in csv_text for value in (student_name, worker_name, "浏览器验收")))
                check("student cannot open dispatch", student.request.get(base + "/tickets/dispatch/").status == 403)

                ticket, url = create_ticket(); assign(url)
                worker.goto(url); form(worker, 'form[action$="/repair/start/"]', {})
                student.goto(base + f"/tickets/{ticket}/cancel/")
                form(student, "form.ticket-form", {"reason": "另行安排"})
                worker.goto(url)
                check("pending_freezes_worker_buttons", worker.locator('form[action*="/repair/"]').count() == 0)
                check("pending_keeps_notes", worker.locator('form[action$="/notes/"]').count() == 1)
                form(worker, 'form[action$="/notes/"]', {"text": "取消待审仍可说明"})
                admin.goto(url); admin.get_by_role("link", name="审核这条申请").click()
                form(admin, "form.ticket-form", {"decision": "rejected", "reason": "继续维修"})
                worker.goto(url)
                check("rejection_restores_actions", worker.locator('form[action$="/repair/progress/"]').count() == 1)
                student.goto(base + f"/tickets/{ticket}/cancel/"); form(student, "form.ticket-form", {"reason": "确认取消"})
                admin.goto(url); admin.get_by_role("link", name="审核这条申请").click()
                form(admin, "form.ticket-form", {"decision": "approved"})
                state(ticket, "cancelled")
                student.goto(url)
                check("cancellation_history_retained", all(t in student.inner_text("body") for t in ["另行安排", "继续维修", "确认取消", "取消待审仍可说明"]))
                ticket, url = create_ticket()
                admin.goto(url); form(admin, 'form[action$="/reject/"]', {"reason": "范围不符"})
                student.goto(url)
                check("rejection_read_only", student.locator('form[action$="/notes/"]').count() == 0)
                denied = student.goto(base + "/tickets/cancellations/")
                check("reporter_admin_page_forbidden", denied.status == 403)
                student.goto(base + "/accounts/login/")
                student.screenshot(path=str(root / f"browser-{label}.png"), full_page=True)
                record["passed"] = True
            except Exception as error:
                record["passed"] = False
                record["error_type"] = type(error).__name__
                record["error"] = str(error)[:1500]
            finally:
                if browser: browser.close()
                record["finished"] = time.time()
                results.append(record)
                (root / "browser-results.json").write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding="utf-8")
                print(json.dumps({k:v for k,v in record.items() if k not in {"executable","checks"}},ensure_ascii=False),flush=True)
    return all(r["passed"] for r in results)


def main():
    import argparse
    import os
    import threading
    os.environ["DJANGO_SETTINGS_MODULE"] = "tools.validation.settings"
    from .prepare import prepare, settings
    from accounts.models import User
    from django.contrib.auth.models import Permission
    from django.contrib.staticfiles.handlers import StaticFilesHandler
    from django.core.servers.basehttp import ThreadedWSGIServer, WSGIRequestHandler
    from django.core.wsgi import get_wsgi_application
    from locations.models import FaultCategory, MaintenanceDepartment
    from tickets.models import DispatchRule

    parser = argparse.ArgumentParser()
    parser.add_argument("--executables", type=Path, required=True)
    mapping = json.loads(parser.parse_args().executables.read_text(encoding="utf-8-sig"))
    if not mapping:
        parser.error("Provide at least one browser")
    prepare(ticket_count=0)
    manager = User.objects.get(username="validation-15")
    manager.user_permissions.add(Permission.objects.get(codename="review_maintenance_material"))
    categories = []
    for i in range(len(mapping)):
        category = FaultCategory.objects.create(name=f"模拟线路组{i}", suggested_department=MaintenanceDepartment.objects.get())
        DispatchRule.objects.create(category=category, code="v1.electrical", skill=category.name)
        categories.append(category)
    # The isolated server shares only the in-memory mailbox with the UI driver.
    with ThreadedWSGIServer(("127.0.0.1", 0), WSGIRequestHandler) as server:
        server.set_app(StaticFilesHandler(get_wsgi_application()))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            return validate(settings.VALIDATION_ROOT, f"http://127.0.0.1:{server.server_port}", mapping, categories)
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
