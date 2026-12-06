"""Four installed browser copies: P1 upload, transfer, rating, notification and query UI."""
import argparse, io, json, os, subprocess, sys, time
from pathlib import Path
from urllib.request import urlopen


def main():
    parser=argparse.ArgumentParser();parser.add_argument("--executables",type=Path,required=True);args=parser.parse_args()
    os.environ["DJANGO_SETTINGS_MODULE"]="tools.validation.settings"
    import django;django.setup()
    from django.conf import settings
    from accounts.models import User
    from tickets.models import Ticket
    from tickets.repair_services import start_repair,submit_repair_result,confirm_repair_result
    from tools.validation.prepare import prepare
    from PIL import Image
    from playwright.sync_api import sync_playwright,expect
    prepare();root=settings.VALIDATION_ROOT
    fixture=json.loads((root/"fixture.json").read_text())
    student=User.objects.get(username="validation-0");worker=User.objects.get(username="validation-10")
    completed=[]
    for index in (0,10,20,30):
        ticket=Ticket.objects.get(pk=fixture["tickets"][index]["id"])
        ticket=start_repair(ticket_id=ticket.pk,actor=worker,version=ticket.repair_version)
        ticket=submit_repair_result(ticket_id=ticket.pk,actor=worker,version=ticket.repair_version,content="UI评价准备")
        result=ticket.repair_results.get()
        ticket=confirm_repair_result(ticket_id=ticket.pk,actor=student,version=ticket.repair_version,result_id=result.pk,decision="resolved")
        completed.append(ticket.pk)
    image=root/"upload.png";Image.new("RGB",(10,10),"green").save(image)
    log=(root/"server.log").open("w")
    server=subprocess.Popen([sys.executable,"manage.py","runserver","127.0.0.1:8776","--noreload","--insecure"],stdout=log,stderr=log,creationflags=subprocess.CREATE_NO_WINDOW)
    base="http://127.0.0.1:8776";results=[]
    try:
        for attempt in range(100):
            try:urlopen(base+"/accounts/login/",timeout=1);break
            except OSError:time.sleep(.2)
        with sync_playwright() as pw:
            for index,(name,exe) in enumerate(json.loads(args.executables.read_text()).items()):
                b=pw.chromium.launch(executable_path=exe,headless=True)
                record={"browser":name,"version":b.version,"checks":[],"passed":False}
                try:
                    student_page=b.new_page();admin=b.new_page();old=b.new_page()
                    def login(page,username):
                        page.goto(base+"/accounts/login/");page.locator('[name="username"]').fill(username);page.locator('[name="password"]').fill(fixture["password"]);page.locator('form.login-form button[type="submit"]').click();page.wait_for_url(base+"/")
                    for page,username in ((student_page,"validation-0"),(admin,"validation-15"),(old,"validation-10")):login(page,username)
                    pk=fixture["tickets"][40+index*10]["id"]
                    student_page.goto(f"{base}/tickets/{pk}/")
                    form=student_page.locator('form[action$="/photos/"]')
                    form.locator('input[type="file"]').set_input_files({"name":"bad.txt","mimeType":"text/plain","buffer":b"bad"});form.locator('button').click()
                    expect(student_page.locator('body')).to_contain_text("JPG")
                    form=student_page.locator('form[action$="/photos/"]');form.locator('input[type="file"]').set_input_files(str(image));form.locator('button').click()
                    expect(student_page.locator('.photo-gallery img')).to_have_count(1)
                    photo=student_page.locator('.photo-gallery img').get_attribute('src')
                    old.goto(f"{base}/tickets/{pk}/");expect(old.locator('#chat-content')).to_be_enabled()
                    admin.goto(f"{base}/tickets/{pk}/");f=admin.locator('form[action$="/transfer/"]');f.locator('[name="worker"]').select_option(str(fixture["users"][11]["id"]));f.locator('[name="reason"]').fill("UI转派验收");f.locator('button').click()
                    expect(old.locator('#chat-messages li')).to_have_count(0);expect(old.locator('#chat-content')).to_be_disabled(timeout=10000)
                    assert old.request.get(base+photo).status==404
                    record["checks"].append("invalid upload feedback, real photo upload/display, UI transfer and existing old polling/photo access revoked")
                    student_page.goto(f"{base}/tickets/{completed[index]}/");f=student_page.locator('form[action$="/rating/"]');f.locator('[name="stars"]').select_option("5");f.locator('[name="comment"]').fill("P1浏览器评价");f.locator('button').click();expect(student_page.locator('body')).to_contain_text("P1浏览器评价")
                    admin.goto(f"{base}/tickets/{completed[index]}/");f=admin.locator('form[action$="/rating/hide/"]');f.locator('[name="reason"]').fill("UI审核隐藏");f.locator('button').click();student_page.reload();expect(student_page.locator('body')).to_contain_text("评语已隐藏")
                    admin.get_by_text("查看评价原文与隐藏审计",exact=True).click();expect(admin.locator('body')).to_contain_text("P1浏览器评价")
                    record["checks"].append("rating form submission, hidden comment feedback and administrator audit original")
                    admin.goto(base+"/admin-dashboard/");expect(admin.locator('.statistics-cards article')).to_have_count(8)
                    admin.goto(base+"/tickets/manage/?status=pending_work&building=验收教学楼");admin.get_by_text("下一页",exact=True).click();assert "status=pending_work" in admin.url and "page=2" in admin.url
                    admin.goto(base+"/tickets/manage/?start_date=2026-12-06&end_date=2026-12-01");expect(admin.locator('.errorlist')).not_to_have_count(0)
                    student_page.goto(base+"/notifications/");expect(student_page.locator('body')).to_contain_text("通知")
                    record["checks"].append("statistics, composed snapshot filter, pagination retains conditions, invalid dates feedback and private notification page")
                    record["passed"]=True
                except Exception as exc:record["error_type"]=type(exc).__name__;record["error"]=str(exc)[:1500]
                finally:b.close();results.append(record);(root/"p1-browser-results.json").write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding="utf8");print(json.dumps(record,ensure_ascii=False),flush=True)
        assert all(r["passed"] for r in results)
    finally:server.terminate();server.wait(timeout=15);log.close()

if __name__=="__main__":main()
