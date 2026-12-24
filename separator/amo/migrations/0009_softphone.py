"""amoCRM calls move to the browser softphone (waba.WebCall).

The previous release keeps reading amo_call and amo_route.recording during the deploy, so the database keeps both
(compat: amo-call-table, amo-route-recording) and only the state drops them:
- amo_call loses its foreign key constraints, so a number or an installation can be deleted while the table exists;
- amo_route.recording becomes nullable, so new routes are created without it.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("amo", "0008_app_chat_bot_id"),
        ("waba", "0046_web_softphone"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.AlterField(
                    model_name="call",
                    name="phone",
                    field=models.ForeignKey(
                        db_constraint=False, on_delete=django.db.models.deletion.DO_NOTHING,
                        related_name="amo_calls", to="waba.phone",
                    ),
                ),
                migrations.AlterField(
                    model_name="call",
                    name="installation",
                    field=models.ForeignKey(
                        db_constraint=False, null=True, on_delete=django.db.models.deletion.DO_NOTHING,
                        related_name="calls", to="amo.installation",
                    ),
                ),
                migrations.AlterField(
                    model_name="route",
                    name="recording",
                    field=models.BooleanField(default=True, null=True, help_text="Record calls in the widget"),
                ),
            ],
            state_operations=[
                migrations.DeleteModel(name="Call"),
                migrations.RemoveField(model_name="route", name="recording"),
            ],
        ),
    ]
