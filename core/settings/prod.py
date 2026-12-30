import os

from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured

from .core import *  # noqa

if not FIELD_ENCRYPTION_KEYS:
    raise ImproperlyConfigured('FIELD_ENCRYPTION_KEYS is required, see docs/setup.md.')
for _key in FIELD_ENCRYPTION_KEYS:
    try:
        Fernet(_key)
    except ValueError:
        raise ImproperlyConfigured(
            'FIELD_ENCRYPTION_KEYS contains an invalid key, see docs/setup.md.'
        ) from None

DEBUG = False

STATIC_URL = '/static/'
MEDIA_URL = '/media/'

MEDIA_ROOT = '/home/web/media'
STATIC_ROOT = '/home/web/static'
ALLOWED_HOSTS = ['timesheets.kartoza.com']

STATICFILES_STORAGE = 'core.storage.BigBlindManifestStaticFilesStorage'

SPECTACULAR_SETTINGS['SERVERS'] = [
    {'url': 'https://timesheets.kartoza.com', 'description': 'Production server'},
]
