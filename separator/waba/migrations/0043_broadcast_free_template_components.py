import django.db.models.deletion
from django.db import migrations, models


def delete_templates_without_waba(apps, schema_editor):
    apps.get_model("waba", "Template").objects.filter(waba__isnull=True).delete()


class Migration(migrations.Migration):
    """Templates keep Meta's components in one JSON field; the component tables, content and owner go at once
    (approved by the owner). Components are loaded again by `manage.py sync_waba_templates`."""

    dependencies = [
        ('waba', '0042_phone_calls_date_end'),
    ]

    operations = [
        migrations.AddField(
            model_name='templatebroadcast',
            name='free',
            field=models.BooleanField(db_default=False, default=False, help_text='Sent within the free limit with an unpaid knot: no broadcast marker, statuses not tracked'),
        ),
        migrations.RunPython(delete_templates_without_waba, migrations.RunPython.noop),
        migrations.DeleteModel(name='TemplateComponentPositionalParam'),
        migrations.DeleteModel(name='TemplateComponentNamedParam'),
        migrations.DeleteModel(name='TemplateComponentButton'),
        migrations.DeleteModel(name='TemplateComponent'),
        migrations.RemoveField(model_name='template', name='content'),
        migrations.RemoveField(model_name='template', name='owner'),
        migrations.AddField(
            model_name='template',
            name='components',
            field=models.JSONField(blank=True, default=list, help_text='Template components as Meta returns them'),
        ),
        migrations.AlterField(
            model_name='template',
            name='waba',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='templates', to='waba.waba'),
        ),
    ]
