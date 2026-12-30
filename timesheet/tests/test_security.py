import json
from unittest.mock import MagicMock, patch

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from rest_framework.authtoken.models import Token

from timesheet.models import Timelog
from timesheet.tests.model_factories import (
    ActivityFactory, TaskFactory, TimelogFactory, UserFactory
)
from timesheet.utils.sanitize import sanitize_html

User = get_user_model()
XSS = '<p>hi</p><img src=x onerror=alert(1)><script>alert(1)</script>'


class JsonTestCase(TestCase):
    def send(self, method, url, data):
        return getattr(self.client, method)(
            url, json.dumps(data), content_type='application/json')


class TestTimelogOwnership(JsonTestCase):
    def setUp(self):
        self.user = UserFactory.create()
        self.victim = UserFactory.create()
        self.task = TaskFactory.create()
        self.activity = ActivityFactory.create()
        self.log = TimelogFactory.create(
            user=self.victim, task=self.task, description='<p>private</p>')
        self.client.force_login(self.user)

    def payload(self, **extra):
        return {
            'description': '<p>changed</p>',
            'start_time': self.log.start_time.isoformat(),
            'end_time': self.log.end_time.isoformat(),
            'task': {'id': self.task.id},
            'project': {'id': self.task.project.id},
            'activity': {'id': self.activity.id},
            **extra,
        }

    def assert_log_untouched(self):
        self.log.refresh_from_db()
        self.assertEqual(self.log.description, '<p>private</p>')

    def test_list_and_detail_hide_other_users_logs(self):
        own = TimelogFactory.create(user=self.user, description='<p>own</p>')
        response = self.client.get('/api/timesheet/')
        self.assertEqual(
            [log['description'] for log in response.json()], ['<p>own</p>'])
        self.assertEqual(
            self.client.get(f'/api/timesheet/{own.id}/').status_code, 200)
        self.assertEqual(
            self.client.get(f'/api/timesheet/{self.log.id}/').status_code, 404)

    def test_cannot_update_other_users_log(self):
        response = self.send(
            'put', f'/api/timesheet/{self.log.id}/',
            self.payload(editing=True))
        self.assertEqual(response.status_code, 404)
        self.assert_log_untouched()

    def test_cannot_create_log_for_other_user(self):
        response = self.send(
            'post', '/api/timesheet/',
            self.payload(user={'id': self.victim.id}))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Timelog.objects.count(), 1)

    def test_cannot_use_other_users_log_as_parent(self):
        response = self.send(
            'post', '/api/timesheet/', self.payload(parent=self.log.id))
        self.assertEqual(response.status_code, 400)

        own = TimelogFactory.create(user=self.user, task=self.task)
        response = self.send(
            'put', f'/api/timesheet/{own.id}/',
            self.payload(parent=self.log.id, editing=True))
        self.assertEqual(response.status_code, 400)
        self.assert_log_untouched()

    def test_own_parent_still_works(self):
        own = TimelogFactory.create(user=self.user, task=self.task)
        response = self.send(
            'post', '/api/timesheet/',
            self.payload(parent=own.id, start_time=own.start_time.isoformat()))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['parent'], own.id)

    def test_delete_is_limited_to_own_logs(self):
        own = [TimelogFactory.create(user=self.user) for _ in range(2)]
        response = self.send(
            'post', '/api/delete-time-log/', {'id': self.log.id})
        self.assertEqual(response.status_code, 404)
        response = self.send(
            'post', '/api/delete-time-log/', {'id': own[0].id})
        self.assertEqual(response.status_code, 200)
        self.send('post', '/api/delete-all-time-logs/',
                  {'ids': [self.log.id, own[1].id]})
        self.assertEqual(list(Timelog.objects.all()), [self.log])


class TestDescriptionSanitizing(JsonTestCase):
    def setUp(self):
        self.user = UserFactory.create()
        self.task = TaskFactory.create()
        self.activity = ActivityFactory.create()
        self.client.force_login(self.user)

    def payload(self):
        return {
            'description': XSS,
            'start_time': '2024-03-06T09:00:00Z',
            'task': {'id': self.task.id},
            'project': {'id': self.task.project.id},
            'activity': {'id': self.activity.id},
        }

    def test_descriptions_are_sanitized_on_write(self):
        log_id = self.send(
            'post', '/api/timesheet/', self.payload()).json()['id']
        log = Timelog.objects.get(id=log_id)
        self.assertEqual(log.description, '<p>hi</p>')

        self.send('put', f'/api/timesheet/{log_id}/', self.payload())
        log.refresh_from_db()
        self.assertEqual(log.description, '<p>hi</p>')

        self.send('post', '/api/pause-timesheet/',
                  {'id': log_id, 'description': XSS})
        log.refresh_from_db()
        self.assertTrue(log.is_paused)
        self.assertEqual(log.description, '<p>hi</p>')

    def test_existing_descriptions_are_sanitized_on_read(self):
        log = TimelogFactory.create(user=self.user, description=XSS)
        self.assertEqual(
            self.client.get('/api/timelog/').json()[0]['description'],
            '<p>hi</p>')
        self.assertEqual(
            self.client.get(f'/api/timesheet/{log.id}/').json()['description'],
            '<p>hi</p>')

    def test_editor_formatting_survives(self):
        for html in (
            '<ul><li class="ql-indent-1">[3]&nbsp;<strong>a</strong></li></ul>',
            '<p class="ql-align-center"><em>a</em> <s>b</s></p>',
            '<pre class="ql-syntax">x = 1</pre>',
        ):
            self.assertEqual(sanitize_html(html), html)
        self.assertIn(
            'href="https://example.com"',
            sanitize_html('<a href="https://example.com">x</a>'))

    def test_unsafe_links_and_classes_are_removed(self):
        self.assertNotIn(
            'javascript',
            sanitize_html('<a href="javascript:alert(1)">x</a>'))
        self.assertEqual(sanitize_html('<p class="MuiModal">x</p>'), '<p>x</p>')


class TestSignupClosed(JsonTestCase):
    def test_signup_does_not_create_an_account(self):
        self.client.post('/accounts/signup/', {
            'email': 'new@example.org', 'username': 'newbie',
            'password1': 'x9!kfjwQz1', 'password2': 'x9!kfjwQz1',
        })
        self.assertFalse(User.objects.filter(username='newbie').exists())
        self.assertEqual(self.client.get('/api/timesheet/').status_code, 401)

    @patch('timesheet.utils.erp.requests')
    def test_shared_token_is_not_used_without_own_credentials(self, requests):
        self.client.force_login(UserFactory.create())
        self.assertEqual(
            self.client.post('/api/submit-timesheet/').status_code, 403)
        self.assertEqual(
            self.client.post('/api/pull-projects/').status_code, 401)
        requests.get.assert_not_called()
        requests.post.assert_not_called()

    @patch('timesheet.api_views.timesheet.push_timesheet_to_erp')
    def test_submit_works_with_own_credentials(self, push):
        user = UserFactory.create()
        user.profile.api_key = 'key'
        user.profile.api_secret = 'secret'
        user.profile.save()
        self.client.force_login(user)
        self.assertEqual(
            self.client.post('/api/submit-timesheet/').status_code, 200)
        push.assert_called_once()


class TestERPNextLogin(TestCase):
    email = 'newhire@example.org'

    def erpnext_login(self, email=None):
        client = Client()
        session = client.session
        session['erpnext_oauth_login_state'] = 'state'
        session.save()
        token, profile, employee = (
            MagicMock(status_code=200) for _ in range(3))
        token.json.return_value = {'access_token': 'erp-token'}
        profile.json.return_value = {
            'email': email or self.email,
            'given_name': 'New', 'family_name': 'Hire'}
        employee.json.return_value = {'data': []}
        path = 'timesheet.api_views.erpnext_oauth.requests'
        with patch(f'{path}.post', return_value=token), \
                patch(f'{path}.get', side_effect=[profile, employee]):
            response = client.get(
                '/api/erpnext-oauth/login/callback/?code=c&state=state')
        self.assertEqual(response.status_code, 302)
        return User.objects.get(pk=client.session['_auth_user_id'])

    def test_users_cannot_change_their_email(self):
        user = UserFactory.create()
        email = user.email
        self.client.force_login(user)
        self.assertEqual(self.client.get('/manage/').status_code, 200)
        self.client.post('/manage/', {'email': self.email})
        for action in ('action_add', 'action_primary'):
            self.client.post(
                '/accounts/email/', {'email': self.email, action: ''})
        user.refresh_from_db()
        self.assertEqual(user.email, email)
        self.assertFalse(
            EmailAddress.objects.filter(email=self.email).exists())

    def test_first_login_revokes_credentials_of_a_claimed_account(self):
        squatter = UserFactory.create(email=self.email)
        Token.objects.create(user=squatter, key='squatter-token')
        attacker = Client()
        self.assertTrue(attacker.login(
            username=squatter.username, password='password'))

        user = self.erpnext_login()

        self.assertEqual(user.pk, squatter.pk)
        self.assertFalse(user.has_usable_password())
        self.assertFalse(Token.objects.filter(key='squatter-token').exists())
        self.assertEqual(
            attacker.get('/api/erpnext-oauth/status/').status_code, 401)

    def test_later_logins_keep_credentials(self):
        user = self.erpnext_login()
        token = Token.objects.get(user=user)
        user.set_password('chosen-later')
        user.save()

        self.assertEqual(self.erpnext_login().pk, user.pk)
        user.refresh_from_db()
        self.assertTrue(user.check_password('chosen-later'))
        self.assertTrue(Token.objects.filter(key=token.key).exists())

    def test_staff_keep_their_password(self):
        staff = UserFactory.create(email=self.email, is_staff=True)
        self.assertEqual(self.erpnext_login().pk, staff.pk)
        staff.refresh_from_db()
        self.assertTrue(staff.check_password('password'))

    def test_duplicate_emails_do_not_block_login(self):
        UserFactory.create(email=self.email)
        real = UserFactory.create(email=self.email, username=self.email)
        self.assertEqual(self.erpnext_login().pk, real.pk)

    def test_taken_username_does_not_block_login(self):
        squatter = UserFactory.create(username=self.email)
        user = self.erpnext_login()
        self.assertNotEqual(user.pk, squatter.pk)
        self.assertEqual(user.email, self.email)
