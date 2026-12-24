from django.db import migrations


class Migration(migrations.Migration):
    """The CRM chat id is the client's Telegram id now. The column stays for the previous release and is dropped
    in a later one (docs/compat-pending.toml, telegram-chat-crm-chat-id)."""

    dependencies = [
        ("telegram", "0001_tg"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="chat", name="crm_chat_id"),
            ],
            database_operations=[],
        ),
    ]
