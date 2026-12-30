from django.contrib.auth import SESSION_KEY
from django.test import Client, TestCase, override_settings

from .models import MaintenanceApplication, User


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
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

    def test_browser_entry_bootstrap_and_static_assets(self):
        response = self.client.get('/accounts/login/', HTTP_ACCEPT='text/html')
        self.assertContains(response, 'data-new-scope=')
        self.assertEqual(response['Cache-Control'], 'no-store')
        response = self.client.get('/session/' + 'e' * 32 + '/accounts/login/')
        self.assertContains(response, '/static/js/session-context.js?v=1')
