import os
import subprocess
import sys
from importlib import import_module
from io import StringIO
from types import SimpleNamespace

from cryptography.fernet import Fernet
from django.apps import apps
from django.conf import settings
from django.core.exceptions import FieldError
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from preferences import preferences

from timesheet.fields import DecryptionError, decrypt, encrypt
from timesheet.models import TimesheetPreferences
from timesheet.models.profile import Profile
from timesheet.tests.model_factories import UserFactory

OLD, NEW = (Fernet.generate_key().decode() for _ in range(2))
SECRETS = {
    'api_key': 'plain-key',
    'api_secret': 'plain-secret',
    'erpnext_oauth_access_token': 'plain-access',
    'erpnext_oauth_refresh_token': 'plain-refresh',
}


def raw_rows(model, *columns):
    with connection.cursor() as cursor:
        cursor.execute(
            f'SELECT {", ".join(columns)} FROM {model._meta.db_table}')
        return cursor.fetchall()


def write_raw(model, **values):
    with connection.cursor() as cursor:
        cursor.execute(
            f'UPDATE {model._meta.db_table} SET '
            + ', '.join(f'{column} = %s' for column in values),
            list(values.values()))


@override_settings(FIELD_ENCRYPTION_KEYS=[OLD])
class TestEncryptedCredentials(TestCase):
    def setUp(self):
        self.profile = UserFactory.create().profile
        Profile.objects.filter(pk=self.profile.pk).update(**SECRETS)

    def assert_secrets_readable(self):
        self.profile.refresh_from_db()
        for name, value in SECRETS.items():
            self.assertEqual(getattr(self.profile, name), value)

    def test_database_holds_no_plain_text(self):
        prefs = preferences.TimesheetPreferences
        prefs.admin_token = 'plain-admin'
        prefs.save()

        for value in raw_rows(Profile, *SECRETS)[0]:
            self.assertTrue(value.startswith('enc:'))
            self.assertNotIn('plain', value)
        self.assertTrue(raw_rows(
            TimesheetPreferences, 'admin_token')[0][0].startswith('enc:'))
        self.assert_secrets_readable()
        self.assertEqual(
            TimesheetPreferences.objects.get().admin_token, 'plain-admin')
        self.assertEqual(self.profile.token, 'plain-key:plain-secret')

    def test_empty_values_stay_queryable(self):
        Profile.objects.update(api_key=None, api_secret='')
        self.assertEqual(
            raw_rows(Profile, 'api_key', 'api_secret'), [(None, '')])
        self.assertFalse(Profile.objects.filter(api_key__isnull=False).exists())
        with self.assertRaises(FieldError):
            Profile.objects.filter(api_key='plain-key').exists()

    def test_wrong_key_raises_and_can_be_cleared(self):
        with override_settings(FIELD_ENCRYPTION_KEYS=[NEW]):
            with self.assertRaises(DecryptionError):
                self.profile.refresh_from_db()
            errors = StringIO()
            call_command('reencrypt_credentials', stdout=StringIO(), stderr=errors)
            self.assertIn('cannot decrypt api_key', errors.getvalue())
        self.assert_secrets_readable()

        with override_settings(FIELD_ENCRYPTION_KEYS=[NEW]):
            call_command('reencrypt_credentials', '--clear-unreadable',
                         stdout=StringIO(), stderr=StringIO())
            self.profile.refresh_from_db()
            self.assertIsNone(self.profile.api_key)

    def test_key_rotation(self):
        with override_settings(FIELD_ENCRYPTION_KEYS=[NEW, OLD]):
            self.assert_secrets_readable()
            call_command('reencrypt_credentials', stdout=StringIO())
        with override_settings(FIELD_ENCRYPTION_KEYS=[NEW]):
            self.assert_secrets_readable()

    def test_data_migration_in_both_directions(self):
        migration = import_module(
            'timesheet.migrations.0057_encrypt_existing_credentials')
        preferences.TimesheetPreferences
        write_raw(Profile, **SECRETS)
        write_raw(TimesheetPreferences, admin_token='plain-admin')
        self.assert_secrets_readable()

        editor = SimpleNamespace(connection=connection)
        migration.encrypt(apps, editor)
        raw = raw_rows(Profile, *SECRETS)[0]
        self.assertTrue(all(value.startswith('enc:') for value in raw))
        self.assertEqual([decrypt(v) for v in raw], list(SECRETS.values()))

        migration.decrypt(apps, editor)
        self.assertEqual(
            raw_rows(Profile, *SECRETS)[0], tuple(SECRETS.values()))
        self.assertEqual(
            raw_rows(TimesheetPreferences, 'admin_token'), [('plain-admin',)])


@override_settings(FIELD_ENCRYPTION_KEYS=[OLD])
class TestCredentialAdmin(TestCase):
    def setUp(self):
        self.user = UserFactory.create()
        Profile.objects.filter(user=self.user).update(**SECRETS)
        self.url = reverse('admin:auth_user_change', args=[self.user.pk])
        self.client.force_login(
            UserFactory.create(is_staff=True, is_superuser=True))

    def save(self, **changes):
        response = self.client.get(self.url)
        data = {}
        forms = [response.context['adminform'].form]
        for formset in response.context['inline_admin_formsets']:
            forms += [formset.formset.management_form, *formset.formset.forms]
        for form in forms:
            for field in form:
                value = field.value()
                if field.name in (*SECRETS, 'profile_picture') or value is None or value is False:
                    continue
                if field.name in ('date_joined', 'last_login'):
                    data[f'{field.html_name}_0'] = value.strftime('%Y-%m-%d')
                    data[f'{field.html_name}_1'] = value.strftime('%H:%M:%S')
                else:
                    data[field.html_name] = value
        data.update({
            f'profile-0-{name}': value for name, value in changes.items()})
        response = self.client.post(self.url, data)
        self.assertEqual(
            response.status_code, 302,
            getattr(response, 'context', None) and response.context['errors'])
        return Profile.objects.get(user=self.user)

    def test_saved_secrets_are_not_sent_to_the_browser(self):
        html = self.client.get(self.url).content.decode()
        self.assertIn('profile-0-api_key-clear', html)
        for value in SECRETS.values():
            self.assertNotIn(value, html)

        prefs = preferences.TimesheetPreferences
        prefs.admin_token = 'plain-admin'
        prefs.save()
        html = self.client.get(reverse(
            'admin:timesheet_timesheetpreferences_change', args=[prefs.pk]
        )).content.decode()
        self.assertIn('admin_token-clear', html)
        self.assertNotIn('plain-admin', html)

    def test_blank_keeps_new_value_replaces_and_checkbox_clears(self):
        profile = self.save(timezone='Africa/Johannesburg')
        self.assertEqual(profile.timezone, 'Africa/Johannesburg')
        for name, value in SECRETS.items():
            self.assertEqual(getattr(profile, name), value)

        profile = self.save(**{'api_key': 'new-key', 'api_secret-clear': 'on'})
        self.assertEqual(profile.api_key, 'new-key')
        self.assertIsNone(profile.api_secret)
        self.assertEqual(profile.erpnext_oauth_access_token, 'plain-access')


class TestProductionKeys(SimpleTestCase):
    def import_production(self, keys):
        env = {**os.environ, 'FIELD_ENCRYPTION_KEYS': keys, 'SENTRY_DSN': ''}
        return subprocess.run(
            [sys.executable, '-c', 'import core.settings.prod'],
            cwd=settings.BASE_DIR, env=env, capture_output=True, text=True)

    def test_production_requires_valid_keys(self):
        for keys in ('', 'not-a-key'):
            result = self.import_production(keys)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('FIELD_ENCRYPTION_KEYS', result.stderr)
        result = self.import_production(f'{NEW}, {OLD}')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_same_value_encrypts_differently(self):
        self.assertNotEqual(encrypt('a'), encrypt('a'))
