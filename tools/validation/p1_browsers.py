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
    from locations.models import Building, FaultCategory
    from tickets.services import create_ticket, accept_and_assign_ticket
    from tools.validation.p1_assertions import assert_ticket_page
    from urllib.parse import urlencode, urlsplit, parse_qs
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
    # Decoys differ in one condition each; dropping either condition must change
    # both the total and the page contents, even though the request returns 200.
    alternate_building = Building.objects.create(name="筛选排除楼", building_type="teach")
    original_building = Building.objects.get(pk=fixture["building"])
    original_category = FaultCategory.objects.get(pk=fixture["category"])
    alternate_category = FaultCategory.objects.create(
        name="筛选排除类别", suggested_department=original_category.suggested_department,
    )
    admin_user = User.objects.get(username="validation-15")
    for i in range(25):
        for building, category in ((alternate_building, original_category), (original_building, alternate_category)):
            extra = create_ticket(reporter=student, building=building, fault_category=category,
                                  title="筛选不匹配样本", description="验收", location_kind="room", room_number="A101")
            accept_and_assign_ticket(ticket=extra, actor=admin_user, worker=worker)
    filters = {"status":"pending_work", "building":"验收教学楼", "category":"验收灯具"}
    expected_ids = list(Ticket.objects.filter(status="pending_work", building_name_snapshot=filters["building"],
                        category_name_snapshot=filters["category"]).order_by("-created_at", "-pk").values_list("pk", flat=True))
    assert len(expected_ids) == 196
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
                        page.goto(base+"/accounts/login/");page.locator('[name="username"]').fill(username);page.locator('[name="password"]').fill(fixture["password"]);page.locator('form.login-form button[type="submit"]').click();page.wait_for_url("**/session/*/")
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
                    admin.goto(base+"/admin-dashboard/")
                    counts = admin.locator('[aria-label="工单数量"] article')
                    expect(counts).to_have_count(8)
                    expect(counts.first.locator("strong")).to_have_text("250")
                    expect(admin.locator('[aria-label="维修指标"] h2')).to_have_text(
                        ["完成率", "平均维修时长（小时）", "满意度", "取消待审"])
                    admin.goto(base+"/tickets/manage/?"+urlencode(filters))
                    assert_ticket_page(admin.content(), expected_ids=expected_ids[:20], total=len(expected_ids))
                    admin.get_by_text("下一页",exact=True).click()
                    actual_params = parse_qs(urlsplit(admin.url).query)
                    assert actual_params == {**{key:[value] for key,value in filters.items()}, "page":["2"]}
                    assert_ticket_page(admin.content(), expected_ids=expected_ids[20:40], total=len(expected_ids))
                    record["filter_evidence"] = {"filters":filters, "total":len(expected_ids), "first_page_ids":expected_ids[:20], "second_page_ids":expected_ids[20:40], "negative_fixtures": {"other_building":25,"other_category":25,"other_status":4}}
                    record["checks"].append("mixed fixtures: exact first/second page IDs and total, all status/building/category parameters retained")
                    admin.goto(base+"/tickets/manage/?start_date=2026-12-06&end_date=2026-12-01");expect(admin.locator('.errorlist')).not_to_have_count(0)
                    student_page.goto(base+"/notifications/");expect(student_page.locator('body')).to_contain_text("通知")
                    record["checks"].append("statistics, composed snapshot filter, pagination retains conditions, invalid dates feedback and private notification page")
                    record["passed"]=True
                except Exception as exc:record["error_type"]=type(exc).__name__;record["error"]=str(exc)[:1500]
                finally:b.close();results.append(record);(root/"p1-browser-results.json").write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding="utf8");print(json.dumps(record,ensure_ascii=False),flush=True)
        assert all(r["passed"] for r in results)
    finally:server.terminate();server.wait(timeout=15);log.close()

if __name__=="__main__":main()
