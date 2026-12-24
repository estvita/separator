"""CRM -> channel side of a knot: deliver an operator message to the linked channel."""


def send_from_crm(task, knot, crm, msg):
    """msg: client, chat_id, text, raw_text, shortcode_text, files, crm_user_id."""
    service = knot.service
    if service == "waba":
        from separator.waba.outbound import send_from_crm as send_waba

        return send_waba(task, knot.waba_phone, crm, msg)

    if service == "waweb":
        from separator.waweb.tasks import send_message

        session_id = str(knot.waweb_session.session)
        if msg["files"]:
            for file in msg["files"]:
                send_message(session_id, msg["client"], file, "media")
            return None
        return send_message(session_id, msg["client"], msg["text"])

    if service == "olx":
        from separator.olx.tasks import crm_user_id, send_message

        client = msg["client"]
        try:
            return send_message(client, msg["text"], msg["files"])
        except Exception as e:
            crm.send_error(client, e, chat_id=client, user_id=crm_user_id(client))
            raise

    if service == "telegram":
        from separator.telegram.outbound import send_from_crm as send_telegram

        return send_telegram(task, knot, crm, msg)

    raise ValueError(f"Unsupported channel for knot {knot.pk}")


def send_sms(task, knot, crm, client, body, crm_user_id, sms_message_id):
    """CRM SMS provider message -> channel."""
    if knot.service == "waba":
        from separator.waba.outbound import send_sms as send_waba_sms

        return send_waba_sms(task, knot.waba_phone, crm, client, body, crm_user_id, sms_message_id)
    if crm and crm_user_id:
        return crm.send_message(client, body, sync=True, manager_id=crm_user_id)
    return None


def mark_read(knot, client, message_id=None):
    """The operator read the client's chat in the CRM: show the client a read receipt.
    message_id is the channel id of the client's last message (WABA needs it). True when the channel took it."""
    if knot.service == "waba":
        from separator.waba.utils import read_status

        phone = knot.waba_phone
        if not message_id or not phone.phone_id or not phone.waba_id:
            return False
        read_status.delay(phone.waba_id, phone.phone_id, message_id)
        return True

    if knot.service == "telegram":
        from separator.telegram.outbound import mark_read as mark_telegram_read

        return mark_telegram_read(knot, client)

    return False


def templates(knot):
    """Approved message templates the knot's channel sends to start a conversation; [] for other channels."""
    if knot.service != "waba" or not knot.waba_phone.waba_id:
        return []
    from separator.waba.models import Template

    result = []
    for template in Template.objects.filter(waba_id=knot.waba_phone.waba_id, status="APPROVED").order_by("name", "lang"):
        params = []
        for part in template.parts:
            if part["type"] == "HEADER" and part["format"] in {"IMAGE", "VIDEO", "DOCUMENT"}:
                params.append("file_link")
            if part["type"] == "BODY" or (part["type"] == "HEADER" and part["format"] == "TEXT"):
                params += [name for name, _example in part["named"]]
                params += [str(position) for position in range(1, len(part["positional"]) + 1)]
            if any(button["dynamic"] for button in part["buttons"]):
                params.append("button_param")
        result.append({"id": template.id, "name": template.name, "lang": template.lang,
                       "category": template.category, "params": params})
    return result


def template_code(knot, name, lang=None, params=None):
    """The send shortcode of the knot's approved template `name` (and `lang`), or None when it has none."""
    found = [item for item in templates(knot) if item["name"] == name and (not lang or item["lang"] == lang)]
    if len(found) != 1:
        return None
    values = "|".join(f"{key}:{str(value).replace('|', ' ')}" for key, value in (params or {}).items())
    return f"template+{found[0]['id']}+{values}"


def foreign_template(knot, text):
    """True when text is a template shortcode by id of a template that is not the knot's own."""
    parts = (text or "").split("+", 2)
    if len(parts) < 2 or parts[0] != "template" or knot.service != "waba":
        return False
    from separator.waba.models import Template

    template = Template.objects.filter(id=parts[1].strip()).only("waba_id").first()
    return bool(template and template.waba_id != knot.waba_phone.waba_id)
