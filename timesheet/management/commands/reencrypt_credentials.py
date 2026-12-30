from django.core.management.base import BaseCommand
from django.db.models import TextField
from django.db.models.functions import Cast

from timesheet.fields import DecryptionError, EncryptedTextField, decrypt
from timesheet.models import TimesheetPreferences
from timesheet.models.profile import Profile


class Command(BaseCommand):
    help = (
        'Encrypt the stored ERPNext credentials again with the first key of '
        'FIELD_ENCRYPTION_KEYS. Run it after adding a key, before removing '
        'the old one.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--clear-unreadable', action='store_true',
            help='Remove credentials that no configured key can decrypt.')

    def handle(self, *args, **options):
        done = unreadable = 0
        for model in (Profile, TimesheetPreferences):
            for field in model._meta.local_fields:
                if not isinstance(field, EncryptedTextField):
                    continue
                empty = None if field.null else ''
                # The cast skips the decryption that the field does on load.
                rows = list(model.objects.annotate(
                    raw=Cast(field.name, TextField())
                ).values_list('pk', 'raw'))
                for pk, raw in rows:
                    if not raw:
                        continue
                    try:
                        value = decrypt(raw)
                        done += 1
                    except DecryptionError:
                        unreadable += 1
                        self.stderr.write(
                            f'{model.__name__} {pk}: cannot decrypt {field.name}')
                        if not options['clear_unreadable']:
                            continue
                        value = empty
                    model.objects.filter(pk=pk).update(**{field.name: value})
        self.stdout.write(f'{done} encrypted, {unreadable} unreadable')
