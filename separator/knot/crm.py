"""Channel -> CRM side of a knot.

Channels talk to the CRM only through ``target(knot)``: a Bitrix24 open line (BitrixTarget)
or an amoCRM chat source (separator.amo.target.AmoChatTarget) with the same methods.
"""

import logging

from kombu.exceptions import OperationalError as KombuOperationalError

logger = logging.getLogger("django")


class BitrixTarget:
    def __init__(self, knot, app_instance, host=None):
        self.knot = knot
        self.line = knot.line
        self.app_instance = app_instance
        if host:
            app_instance.host = host

    @property
    def id(self):
        return self.app_instance.id

    @property
    def connector_code(self):
        return self.line.connector.code

    @property
    def line_id(self):
        return self.line.line_id

    def _message_args(self, client, text):
        return (self.app_instance.id, client, text, self.connector_code, self.line_id)

    def send_message(self, client, text, *, sync=False, **kwargs):
        from separator.bitrix import tasks as bitrix_tasks
        from separator.bitrix.crest import BitrixOperationTimeLimitError

        args = self._message_args(client, text)
        if not sync:
            try:
                task = bitrix_tasks.send_messages.delay(*args, **kwargs)
                return {"queued": True, "task_id": task.id}
            except KombuOperationalError as exc:
                # The broker is unreachable: send to Bitrix24 now instead of failing the caller's task,
                # whose own retry needs the same broker and is dropped when it cannot be published.
                logger.warning("Broker unavailable, sending the message to Bitrix24 directly: %s", exc)
        try:
            return bitrix_tasks.send_messages(*args, **kwargs)
        except BitrixOperationTimeLimitError as exc:
            # The method is blocked for 5 minutes: deliver the message after the block instead of losing it.
            task = bitrix_tasks.send_messages.apply_async(
                args, kwargs, countdown=bitrix_tasks.operation_time_limit_countdown(exc),
            )
            return {"queued": True, "task_id": task.id}

    def send_error(self, client, error_text, **kwargs):
        return self.send_message(client, f"[color=#ff0000]{error_text}[/color]", manager_id=0, **kwargs)

    def send_file(self, client, file_url, filename, **kwargs):
        return self.send_message(client, "", attachments=[{"url": file_url, "name": filename}], **kwargs)

    def file_url(self, content, filename):
        from separator.bitrix.utils import save_temp_file

        return save_temp_file(content, filename, self.app_instance)

    def public_host(self):
        host = getattr(self.app_instance, "host", None)
        if not host and self.app_instance.app and self.app_instance.app.site:
            host = self.app_instance.app.site.domain
        return host

    @property
    def portal(self):
        return self.app_instance.portal

    @property
    def site_id(self):
        app = self.app_instance.app
        return app.site_id if app else None

    @property
    def site_domain(self):
        app = self.app_instance.app
        return app.site.domain if app and app.site_id else None

    @property
    def file_as_url(self):
        return bool(self.app_instance.fileAsUrl)

    def chat_notice(self, chat_id, text):
        return self.call("im.message.add", {"DIALOG_ID": f"chat{chat_id}", "MESSAGE": text, "SYSTEM": "Y"}, sync=False)

    def has_feature(self, code):
        return self.app_instance.has_active_feature(code)

    def call(self, method, params=None, *, sync=True):
        from separator.bitrix import tasks as bitrix_tasks

        if sync:
            return bitrix_tasks.call_api(self.app_instance.id, method, params or {})
        return bitrix_tasks.call_api.delay(self.app_instance.id, method, params or {})

    def update_sms_status(self, message_id, status):
        """A failed update is only logged: the message itself is already handled, its task must not run again."""
        from separator.bitrix import tasks as bitrix_tasks

        try:
            code = bitrix_tasks.sms_sender_code(self.app_instance, self.knot.channel)
            return self.call(
                "messageservice.message.status.update",
                {"CODE": code, "MESSAGE_ID": message_id, "STATUS": status},
            )
        except Exception:
            logger.exception("Bitrix24 SMS status update failed: message %s, status %s", message_id, status)
            return None

    def delivery_status(self, chat_id, message_id):
        from separator.bitrix.utils import send_delivery_status

        return send_delivery_status(self.app_instance.id, self.connector_code, self.line_id, chat_id, message_id)

    def register_sms_sender(self):
        from separator.bitrix import tasks as bitrix_tasks

        bitrix_tasks.messageservice_add.delay(self.app_instance.id, self.knot.id)


def message_read(crm, chat_id, message_id):
    """The client read an operator message. Only a CRM that tracks reads (Twenty) takes it."""
    handler = getattr(crm, "message_read", None)
    if handler:
        handler(chat_id, message_id)


def messages_deleted(crm, chat_id, message_ids):
    """The client deleted messages. True when the CRM removed them itself, so the channel posts no notice."""
    handler = getattr(crm, "messages_deleted", None)
    if not handler:
        return False
    handler(chat_id, message_ids)
    return True


def target(knot, host=None):
    """CRM endpoint of the knot, or None when the channel is not linked to a CRM."""
    if not knot:
        return None
    if knot.twenty_account_id:
        from separator.twenty.target import TwentyTarget

        account = knot.twenty_account
        return TwentyTarget(knot, account, host=host) if account.active else None
    if not knot.line_id:
        return amo_target(knot, host=host)
    line = knot.line
    if not line.connector_id or not line.portal_id:
        return None
    from separator.bitrix.models import AppInstance

    app_instance = (
        AppInstance.objects.filter(portal_id=line.portal_id, app__connectors=line.connector_id)
        .select_related("app", "app__site", "portal")
        .distinct()
        .order_by("id")
        .first()
    )
    if not app_instance:
        logger.warning("Knot %s: no app instance for line %s", knot.pk, line.pk)
        return None
    return BitrixTarget(knot, app_instance, host=host)


def amo_target(knot, host=None):
    """amoCRM chat endpoint of the knot: its source in an installed app with a chat channel."""
    if not knot.amo_source_id:
        return None
    from separator.amo.models import Source

    source = (
        Source.objects.select_related("installation__app__site", "installation__account")
        .filter(pk=knot.amo_source_id)
        .first()
    )
    installation = source.installation if source else None
    if not installation or not installation.active or not installation.app.has_chats:
        logger.warning("Knot %s: amoCRM source without an active chat channel", knot.pk)
        return None
    from separator.amo.target import AmoChatTarget

    return AmoChatTarget(knot, source, host=host)
