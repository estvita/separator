import django.db.models.deletion
from django.db import migrations, models


def routes_from_lines(apps, schema_editor):
    """Numbers with call_dest b24 called the portal of their open line: that portal becomes their route, with the
    SIP line IDs stored on the number. Idempotent: numbers that have a route are skipped.

    waba 0046 dropped voximplant_id and voximplant_reg_id from the model state, the columns stay: read with SQL."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT id, voximplant_id, voximplant_reg_id FROM waba_phone WHERE call_dest = 'b24'")
        sip_ids = {row[0]: (row[1], row[2]) for row in cursor.fetchall()}
    Phone = apps.get_model("waba", "Phone")
    Knot = apps.get_model("knot", "Knot")
    AppInstance = apps.get_model("bitrix", "AppInstance")
    CallRoute = apps.get_model("bitrix", "CallRoute")

    phones = Phone.objects.filter(call_dest="b24", bitrix_call_route__isnull=True)
    for phone in phones.iterator():
        knot = Knot.objects.select_related("line").filter(waba_phone=phone).first()
        line = knot.line if knot else None
        if not line or not line.portal_id or not line.connector_id:
            continue
        app_instance = (
            AppInstance.objects.filter(portal_id=line.portal_id, app__connectors=line.connector_id)
            .distinct()
            .order_by("id")
            .first()
        )
        if not app_instance:
            continue
        voximplant_id, voximplant_reg_id = sip_ids.get(phone.pk, (None, None))
        CallRoute.objects.get_or_create(
            phone=phone,
            defaults={"app_instance": app_instance, "voximplant_id": voximplant_id, "voximplant_reg_id": voximplant_reg_id},
        )


class Migration(migrations.Migration):

    dependencies = [
        ("bitrix", "0049_appinstance_portal_app_id"),
        ("knot", "0002_fill"),
        ("waba", "0046_web_softphone"),
    ]

    operations = [
        migrations.CreateModel(
            name="CallRoute",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("voximplant_id", models.PositiveIntegerField(blank=True, help_text="SIP line ID (voximplant.sip.add ID)", null=True)),
                ("voximplant_reg_id", models.PositiveIntegerField(blank=True, help_text="SIP registration ID (REG_ID)", null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("app_instance", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="call_routes", to="bitrix.appinstance")),
                ("phone", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="bitrix_call_route", to="waba.phone")),
            ],
        ),
        migrations.RunPython(routes_from_lines, migrations.RunPython.noop),
    ]
