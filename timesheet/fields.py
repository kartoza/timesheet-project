import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django import forms
from django.conf import settings
from django.db import models
from django.utils.html import format_html

PREFIX = 'enc:'
CLEAR = object()


class DecryptionError(Exception):
    """A stored value cannot be read with the configured keys."""


def _fernet():
    keys = settings.FIELD_ENCRYPTION_KEYS
    if not keys:
        # Development only, the production settings require real keys.
        digest = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
        keys = [base64.urlsafe_b64encode(digest)]
    return MultiFernet([Fernet(key) for key in keys])


def encrypt(value):
    return PREFIX + _fernet().encrypt(value.encode()).decode()


def decrypt(value):
    """Decrypt a stored value. Rows from before the encryption pass through."""
    if not value or not value.startswith(PREFIX):
        return value
    try:
        return _fernet().decrypt(value[len(PREFIX):].encode()).decode()
    except InvalidToken:
        raise DecryptionError(
            'A stored credential cannot be decrypted. '
            'Check FIELD_ENCRYPTION_KEYS.') from None


class SecretInput(forms.PasswordInput):
    """Never sends the saved value to the browser, only whether there is one."""

    def __init__(self, attrs=None):
        super().__init__({'autocomplete': 'new-password', **(attrs or {})})

    def render(self, name, value, attrs=None, renderer=None):
        html = super().render(name, None, attrs, renderer)
        if not value:
            return html
        return format_html(
            '{} <label><input type="checkbox" name="{}-clear"> Clear</label>'
            '<div class="help">A value is saved. Leave blank to keep it.</div>',
            html, name)

    def value_from_datadict(self, data, files, name):
        value = super().value_from_datadict(data, files, name)
        if not value and f'{name}-clear' in data:
            return CLEAR
        return value


class SecretFormField(forms.CharField):
    widget = SecretInput

    def clean(self, value):
        return value if value is CLEAR else super().clean(value)

    def has_changed(self, initial, data):
        return bool(data)

    def bound_data(self, data, initial):
        return initial


class EncryptedTextField(models.TextField):
    """Text that is encrypted in the database and write-only in forms.

    Empty values are stored as they are, so they can still be told apart in
    queries. The rest cannot be searched, as every encryption is different.
    """

    def from_db_value(self, value, expression, connection):
        return decrypt(value)

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        return encrypt(value) if value else value

    def get_lookup(self, lookup_name):
        return super().get_lookup(lookup_name) if lookup_name == 'isnull' else None

    def formfield(self, **kwargs):
        # The admin passes its own textarea, which would show the value.
        kwargs.update(form_class=SecretFormField, widget=SecretInput)
        return super().formfield(**kwargs)

    def save_form_data(self, instance, data):
        if data is CLEAR:
            setattr(instance, self.attname, None if self.null else '')
        elif data:
            setattr(instance, self.attname, data)
