from django.db import migrations

FIELDS = {
    'Profile': [
        'api_key', 'api_secret',
        'erpnext_oauth_access_token', 'erpnext_oauth_refresh_token',
    ],
    'TimesheetPreferences': ['admin_token'],
}


def encrypt(apps, schema_editor):
    # Plain rows are read as they are, and writing them back encrypts them.
    for name, fields in FIELDS.items():
        rows = apps.get_model('timesheet', name).objects
        for pk, *values in list(rows.values_list('pk', *fields)):
            if any(values):
                rows.filter(pk=pk).update(**dict(zip(fields, values)))


def decrypt(apps, schema_editor):
    connection = schema_editor.connection
    quote = connection.ops.quote_name
    for name, fields in FIELDS.items():
        model = apps.get_model('timesheet', name)
        columns = ', '.join(f'{quote(field)} = %s' for field in fields)
        rows = list(model.objects.values_list('pk', *fields))
        with connection.cursor() as cursor:
            for pk, *values in rows:
                # Bypass the field so the plain values are written.
                cursor.execute(
                    f'UPDATE {quote(model._meta.db_table)} SET {columns} '
                    f'WHERE {quote(model._meta.pk.column)} = %s',
                    [*values, pk])


class Migration(migrations.Migration):

    dependencies = [
        ('timesheet', '0056_encrypt_erpnext_credentials'),
    ]

    operations = [
        migrations.RunPython(encrypt, decrypt),
    ]
