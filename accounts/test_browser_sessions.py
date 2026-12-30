import re

from django.contrib.auth import SESSION_KEY
from django.core import mail
from django.test import Client, TestCase, override_settings

from .models import MaintenanceApplication, User


@override_settings(
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
)
class BrowserSessionTests(TestCase):
    def test_three_accounts_share_cookie_jar_without_sharing_identity(self):
        browser = Client(enforce_csrf_checks=True)
        scopes = ['a' * 32, 'b' * 32, 'c' * 32]
        for scope, role in zip(scopes, ['student', 'teacher', 'maintenance']):
            user = User.objects.create_user(username=role, password='Example!12345',
                                            role=role, approval_status='approved')
            if role == 'maintenance':
                MaintenanceApplication.objects.create(worker=user, status='approved')
            prefix = f'/session/{scope}'
            browser.get(prefix + '/accounts/login/')
            token = browser.cookies[f'csrftoken_{scope}'].value
            response = browser.post(prefix + '/accounts/login/', {
                'username': role, 'password': 'Example!12345', 'csrfmiddlewaretoken': token,
            })
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response['Location'].startswith(prefix + '/'))
            self.assertEqual(browser.cookies[f'sessionid_{scope}']['path'], prefix + '/')
            self.assertTrue(browser.cookies[f'sessionid_{scope}']['httponly'])

        for scope, role in zip(scopes, ['student', 'teacher', 'maintenance']):
            response = browser.get(f'/session/{scope}/accounts/profile/')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.wsgi_request.user.username, role)
            self.assertContains(response, f'/session/{scope}/accounts/logout/')

        browser.post(f'/session/{scopes[0]}/accounts/logout/', {
            'csrfmiddlewaretoken': browser.cookies[f'csrftoken_{scopes[0]}'].value,
        })
        self.assertEqual(browser.get(f'/session/{scopes[0]}/accounts/profile/').status_code, 302)
        for scope, role in zip(scopes[1:], ['teacher', 'maintenance']):
            self.assertEqual(browser.get(f'/session/{scope}/accounts/profile/').wsgi_request.user.username, role)

    def test_new_scope_does_not_inherit_legacy_cookie(self):
        user = User.objects.create_user(username='legacy', approval_status='approved')
        self.client.force_login(user)
        response = self.client.get('/session/' + 'd' * 32 + '/accounts/profile/')
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, response.wsgi_request.session)

    def test_browser_entry_serves_a_normal_login_page_and_static_assets(self):
        response = self.client.get('/accounts/login/', HTTP_ACCEPT='text/html')
        self.assertContains(response, 'class="login-form"')
        self.assertNotContains(response, 'data-new-scope=')
        self.assertNotContains(response, '请启用 JavaScript')
        self.assertEqual(response['Cache-Control'], 'no-store')
        response = self.client.get('/session/' + 'e' * 32 + '/accounts/login/')
        self.assertContains(response, '/static/js/session-context.js?v=1')

    def test_unscoped_login_works_without_the_browser_upgrade_script(self):
        user = User.objects.create_user(
            username='plain-browser', password='Plain!Password2026',
            role='student', approval_status='approved',
        )
        self.assertIsNotNone(user.pk)
        response = self.client.get('/accounts/login/')
        self.assertContains(response, 'class="login-form"')
        response = self.client.post('/accounts/login/', {
            'username': user.username, 'password': 'Plain!Password2026',
        })
        self.assertRedirects(response, '/')
        response = self.client.get('/accounts/profile/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.wsgi_request.user.username, user.username)
        self.assertIn('sessionid', self.client.cookies)
        self.assertFalse([name for name in self.client.cookies if name.startswith('sessionid_')])

    def test_unscoped_html_redirect_keeps_tab_scope_upgrade(self):
        response = self.client.get('/accounts/profile/', HTTP_ACCEPT='text/html')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '/static/js/session-context.js?v=1')
        self.assertContains(response, '/accounts/login/?next=/accounts/profile/')
        self.assertContains(response, 'http-equiv="refresh"')
        self.assertEqual(response['Cache-Control'], 'no-store')
        redirect = self.client.get('/accounts/profile/')
        self.assertEqual(redirect.status_code, 302)
        self.assertEqual(redirect['Location'], '/accounts/login/?next=/accounts/profile/')

    def test_password_reset_link_is_not_bound_to_requesting_scope(self):
        user = User.objects.create_user(
            username='scoped-recovery', email='scoped-recovery@example.com',
            password='Old!Password2026', role='student', approval_status='approved',
        )
        scope = 'f' * 32
        prefix = f'/session/{scope}'
        response = self.client.post(prefix + '/accounts/password-reset/', {
            'username': user.username, 'email': user.email,
        })
        self.assertRedirects(response, prefix + '/accounts/password-reset/done/')
        self.assertEqual(len(mail.outbox), 1)
        link = re.search(r'http://testserver(/accounts/reset/\S+)', mail.outbox[0].body).group(1)
        self.assertNotIn('/session/', link)
        token_page = self.client.get(link, HTTP_ACCEPT='text/html')
        self.assertEqual(token_page.status_code, 302)
        self.assertIn('set-password', token_page['Location'])
        page = self.client.get(link, follow=True)
        self.assertTrue(page.context['validlink'])
        response = self.client.post(page.request['PATH_INFO'], {
            'new_password1': 'New!Password2026', 'new_password2': 'New!Password2026',
        })
        self.assertRedirects(response, '/accounts/reset/complete/')
        user.refresh_from_db()
        self.assertTrue(user.check_password('New!Password2026'))
        self.assertNotIn(SESSION_KEY, self.client.session)
