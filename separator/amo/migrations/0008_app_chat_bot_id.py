from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('amo', '0007_app_widget_code'),
    ]

    operations = [
        migrations.AddField(
            model_name='app',
            name='chat_bot_id',
            field=models.CharField(blank=True, db_default='', help_text="Chats API bot ID (bot.id from amoCRM support's channel registration): sender ref_id of bot messages", max_length=255),
        ),
    ]
