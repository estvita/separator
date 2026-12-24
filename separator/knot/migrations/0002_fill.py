from django.db import migrations

CHANNELS = (
    ("waba", "Phone", "waba_phone"),
    ("waweb", "Session", "waweb_session"),
    ("olx", "OlxUser", "olx_user"),
)


def forward(apps, schema_editor):
    Knot = apps.get_model("knot", "Knot")
    used_lines = set(Knot.objects.exclude(line__isnull=True).values_list("line_id", flat=True))
    conflicts = []
    for app_label, model_name, field in CHANNELS:
        model = apps.get_model(app_label, model_name)
        existing = set(Knot.objects.exclude(**{f"{field}__isnull": True}).values_list(f"{field}_id", flat=True))
        knots = []
        for channel in model.objects.order_by("id").only("id", "line_id", "date_end"):
            if channel.id in existing:
                continue
            line_id = channel.line_id
            if line_id is not None and line_id in used_lines:
                conflicts.append(f"{app_label}.{model_name}:{channel.id} line={line_id}")
                line_id = None
            if line_id is not None:
                used_lines.add(line_id)
            knots.append(Knot(**{f"{field}_id": channel.id}, line_id=line_id, date_end=channel.date_end))
        Knot.objects.bulk_create(knots, batch_size=500)
    if conflicts:
        print("\n  knot: line already taken, left without line: " + ", ".join(conflicts))


def backward(apps, schema_editor):
    Knot = apps.get_model("knot", "Knot")
    AppInstance = apps.get_model("bitrix", "AppInstance")
    for app_label, model_name, field in CHANNELS:
        model = apps.get_model(app_label, model_name)
        for knot in Knot.objects.exclude(**{f"{field}__isnull": True}).select_related("line"):
            values = {"line_id": knot.line_id, "date_end": knot.date_end}
            if field == "waweb_session" and knot.line_id and knot.line.portal_id:
                values["app_instance_id"] = (
                    AppInstance.objects.filter(portal_id=knot.line.portal_id, app__connectors__service="waweb")
                    .order_by("id")
                    .values_list("id", flat=True)
                    .first()
                )
            model.objects.filter(id=getattr(knot, f"{field}_id")).update(**values)
    Knot.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ("knot", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(forward, backward),
    ]
