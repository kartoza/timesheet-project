import logging
import os
from unittest import mock

import sentry_sdk
from django.test import SimpleTestCase
from sentry_sdk.transport import Transport

from core.sentry import SENSITIVE_LOGGERS, init_sentry

SECRET = 'do-not-send'


class RecordingTransport(Transport):
    sent = []

    def capture_envelope(self, envelope):
        self.sent.extend(
            item.payload.get_bytes().decode() for item in envelope.items
        )


class SentryLoggingTest(SimpleTestCase):

    def setUp(self):
        RecordingTransport.sent = []
        real_init = sentry_sdk.init
        patches = (
            mock.patch.dict(
                os.environ, {'SENTRY_DSN': 'https://key@example.invalid/1'}),
            mock.patch('sys.argv', ['manage.py']),
            mock.patch(
                'core.sentry.sentry_sdk.init',
                lambda **options: real_init(
                    transport=RecordingTransport, **options)),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(real_init)  # Without a DSN, this turns Sentry off.
        init_sentry()

    def test_sensitive_loggers_are_never_sent(self):
        for name in SENSITIVE_LOGGERS:
            logging.getLogger(name).error({'Authorization': SECRET})
        logging.getLogger('timesheet.other').error('regular error')
        sentry_sdk.flush()

        payload = ''.join(RecordingTransport.sent)
        self.assertIn('regular error', payload)
        self.assertNotIn(SECRET, payload)
