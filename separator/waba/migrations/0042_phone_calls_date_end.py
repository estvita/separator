from django.db import migrations, models


def copy_extension_dates(apps, schema_editor):
    """The paid period of calls moves from the SIP extension to the number (voip 0004 drops Extension.date_end)."""
    Phone = apps.get_model("waba", "Phone")
    for phone in Phone.objects.filter(sip_extensions__date_end__isnull=False).select_related("sip_extensions"):
        phone.calls_date_end = phone.sip_extensions.date_end
        phone.save(update_fields=["calls_date_end"])


class Migration(migrations.Migration):

    dependencies = [
        ('waba', '0041_delete_bot'),
        ('voip', '0003_encrypt_data'),
    ]

    operations = [
        migrations.AddField(
            model_name='phone',
            name='calls_date_end',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='phone',
            name='call_dest',
            field=models.CharField(blank=True, choices=[('disabled', 'Disabled'), ('b24', 'Bitrix24'), ('ext', 'SIP Extension'), ('pbx', 'SIP Server'), ('amo', 'amoCRM')], default='disabled', max_length=10),
        ),
        migrations.RunPython(copy_extension_dates, migrations.RunPython.noop),
    ]
