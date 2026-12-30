"""Exercise three roles in one browser context using an isolated database."""
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time
from urllib.request import urlopen


def main():
    root = Path('.runtime/validation') / ('run-browser-sessions-' + time.strftime('%Y%m%d-%H%M%S'))
    root.mkdir(parents=True)
    os.environ['VALIDATION_ROOT'] = str(root.resolve())
    os.environ['PYTHON_DOTENV_DISABLED'] = '1'
    os.environ['DJANGO_SETTINGS_MODULE'] = 'tools.validation.settings'
    import django
    django.setup()
    from django.core.management import call_command
    from accounts.models import User, MaintenanceApplication
    from locations.models import Building, FaultCategory, MaintenanceDepartment
    from tickets.services import create_ticket, accept_and_assign_ticket
    from playwright.sync_api import sync_playwright, expect

    call_command('migrate', verbosity=0, interactive=False)
    password = secrets.token_urlsafe(24)
    users = {}
    for index, role in enumerate(('student', 'teacher', 'maintenance', 'admin')):
        users[role] = User.objects.create_user(username='tabs-' + role, password=password,
                                               phone=f'1390000000{index}',
                                               role=role, approval_status='approved')
    MaintenanceApplication.objects.create(worker=users['maintenance'], status='approved')
    department = MaintenanceDepartment.objects.create(name='标签页测试部门')
    department.members.add(users['maintenance'])
    category = FaultCategory.objects.create(name='标签页测试类别', suggested_department=department)
    building = Building.objects.create(name='标签页测试楼', building_type='teach')
    ticket = create_ticket(reporter=users['student'], building=building, fault_category=category,
                           title='标签页会话测试', description='灯具故障', location_kind='room', room_number='101')
    ticket = accept_and_assign_ticket(ticket=ticket, actor=users['admin'], worker=users['maintenance'])
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    with (root / 'server.log').open('w', encoding='utf-8') as log:
        server = subprocess.Popen([sys.executable, 'manage.py', 'runserver', f'127.0.0.1:{port}',
                                   '--noreload', '--insecure'], stdout=log, stderr=log,
                                  creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        try:
            for _ in range(100):
                try:
                    urlopen(base + '/accounts/login/', timeout=1).close()
                    break
                except OSError:
                    time.sleep(.2)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel='msedge', headless=True)
                context = browser.new_context()
                pages = {}
                scopes = {}
                for role in ('student', 'teacher', 'maintenance'):
                    page = context.new_page()
                    pages[role] = page
                    page.goto(base + '/accounts/login/')
                    page.locator('[name=username]').fill('tabs-' + role)
                    page.locator('[name=password]').fill(password)
                    page.locator('form.login-form button[type=submit]').click()
                    page.wait_for_url(re.compile(r'/session/[0-9a-f]{32}/$'))
                    scopes[role] = page.url.split('/session/')[1].split('/')[0]
                assert len(set(scopes.values())) == 3
                for role, page in pages.items():
                    page.goto(base + '/accounts/profile/')
                    expect(page.locator('.account-name')).to_have_text('tabs-' + role)
                    assert scopes[role] in page.url
                    page.reload()
                    expect(page.locator('.account-name')).to_have_text('tabs-' + role)
                    page.locator('.sidebar a').filter(has_text='个人信息').click()
                    expect(page.locator('.account-name')).to_have_text('tabs-' + role)

                student, worker = pages['student'], pages['maintenance']
                for page in (student, worker):
                    page.goto(base + f'/tickets/{ticket.pk}/')
                    page.locator('#chat-open').click()
                    expect(page.locator('#chat-content')).to_be_enabled()
                student.locator('#chat-content').fill('同一浏览器内的学生消息')
                student.locator('#chat-send').click()
                expect(worker.locator('.chat-bubble', has_text='同一浏览器内的学生消息')).to_be_visible()
                worker.locator('#chat-content').fill('维修员独立会话回复')
                worker.locator('#chat-send').click()
                expect(student.locator('.chat-bubble', has_text='维修员独立会话回复')).to_be_visible()
                student.locator('#chat-close').click()
                student.get_by_role('button', name='退出登录', exact=True).click()
                expect(student.locator('form.login-form')).to_be_visible()
                for role in ('teacher', 'maintenance'):
                    pages[role].goto(base + '/accounts/profile/')
                    expect(pages[role].locator('.account-name')).to_have_text('tabs-' + role)

                duplicate = context.new_page()
                duplicate.goto(pages['teacher'].url)
                expect(duplicate.locator('form.login-form')).to_be_visible()
                assert scopes['teacher'] not in duplicate.url
                pages['teacher'].reload()
                expect(pages['teacher'].locator('.account-name')).to_have_text('tabs-teacher')
                browser.close()
            print('PASS: shared browser, three independent roles, refresh, sidebar, two-way chat, isolated logout and copied URL')
        finally:
            server.terminate()
            server.wait(timeout=15)


if __name__ == '__main__':
    main()
