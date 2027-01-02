from django.db import migrations


NAMES = {
    "get_client": "client_read",
    "get_phone_status": "phone_check",
    "get_waba_status": "waba_check",
    "get_sip_status": "sip_check",
    "get_call_permission": "call_permission_check",
    "get_amo_status": "amo_check",
    "get_bitrix_status": "bitrix_check",
    "get_softphone_calls": "softphone_call_list",
    "get_amo_calls": "amo_call_list",
    "list_templates": "template_list",
    "sync_templates": "template_sync",
    "create_template": "template_create",
    "edit_template": "template_edit",
    "delete_template": "template_delete",
    "preview_broadcast": "broadcast_preview",
    "launch_broadcast": "broadcast_launch",
    "get_broadcast": "broadcast_read",
    "cancel_broadcast": "broadcast_cancel",
}


def copy_access(apps, schema_editor):
    """A tool that was turned off or left to staff stays so under its new name. The old name stays too: the previous
    release reads it while the nodes switch."""
    for row in apps.get_model("mcp", "Settings").objects.all():
        access = row.data.get("tools", {})
        copied = {new: access[old] for old, new in NAMES.items() if old in access}
        if copied:
            row.data["tools"] = copied | access
            row.save(update_fields=["data"])


class Migration(migrations.Migration):

    dependencies = [
        ("mcp", "0002_guestbook"),
    ]

    operations = [
        migrations.RunPython(copy_access, migrations.RunPython.noop),
    ]
