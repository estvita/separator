from django.db import migrations


def forward(apps, schema_editor):
    Line = apps.get_model("bitrix", "Line")
    existing = set(Line.objects.filter(connector__isnull=True).values_list("portal_id", "line_id"))
    own = {}
    for portal_id, line_id, name in (
        Line.objects.filter(connector__isnull=False).order_by("id").values_list("portal_id", "line_id", "name")
    ):
        key = (portal_id, line_id)
        if key not in existing and key not in own:
            own[key] = Line(portal_id=portal_id, line_id=line_id, name=name)
    Line.objects.bulk_create(own.values(), batch_size=500)


class Migration(migrations.Migration):
    dependencies = [("bitrix", "0047_line")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
