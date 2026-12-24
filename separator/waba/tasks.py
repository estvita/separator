import time
import redis
import random
import os
import subprocess
import tempfile
import requests
import logging
from celery import shared_task
from urllib3.exceptions import NewConnectionError

from .models import (
    App, PartnerApp, Waba, Phone, Template, Ctwa, CtwaEvents, TemplateBroadcast, TemplateBroadcastRecipient,
)
from .retry import RETRY_KWARGS, TRANSIENT_ERRORS
import separator.waba.utils as utils

from separator.users.models import User
from separator.knot import crm as knot_crm
from separator.knot import jobs as knot_jobs

from django.conf import settings
from django.db import DatabaseError, InterfaceError, connection, models
from django.utils import timezone


redis_client = redis.StrictRedis.from_url(settings.REDIS_URL)
logger = logging.getLogger("waba")


def _normalize_phone_number(phone_number):
    return '+' + ''.join(filter(str.isdigit, phone_number or ''))


def _onboard_waba_assets(
    waba,
    user=None,
    register=True,
    target_phone_number=None,
    target_phone_id=None,
    save_templates=True,
):
    # Common post-token onboarding for Embedded Signup and Hosted Embedded Signup.
    if save_templates:
        utils.save_approved_templates.delay(waba.id)

    resp = utils.call_api(waba=waba, endpoint=f"{waba.waba_id}/phone_numbers")
    phone_numbers = resp.get('data', {})


    target_phone_number = _normalize_phone_number(target_phone_number) if target_phone_number else None
    target_phone_id = str(target_phone_id) if target_phone_id else None
    matched_target = False

    for phone_data in phone_numbers:
        phone_type = "cloud"
        phone_id = phone_data.get('id')
        pin = f"{random.randint(0, 999999):06d}"
        phone_number = phone_data.get('display_phone_number')
        normalized_phone_number = _normalize_phone_number(phone_number)
        if target_phone_id and str(phone_id) != target_phone_id:
            continue
        if target_phone_number and normalized_phone_number != target_phone_number:
            continue
        if target_phone_id or target_phone_number:
            matched_target = True

        biz_data = utils.call_api(waba=waba, endpoint=f"{phone_id}?fields=is_on_biz_app,platform_type")
        is_on_biz_app = biz_data.get("is_on_biz_app")

        registered = False
        if is_on_biz_app and biz_data.get("platform_type") == "CLOUD_API":
            phone_type = "app"
        elif register:
            payload = {
                'messaging_product': 'whatsapp',
                'pin': pin
            }
            try:
                utils.call_api(waba=waba, endpoint=f"{phone_id}/register", method="post", payload=payload)
                registered = True
            except TRANSIENT_ERRORS:
                raise
            except Exception as e:
                error_data = e.args[0] if e.args and isinstance(e.args[0], dict) else {}
                error = error_data.get("error") if isinstance(error_data, dict) else {}
                if isinstance(error, dict) and error.get("code") == 133005:
                    logger.warning(
                        "WABA phone register skipped by PIN mismatch: waba_id=%s phone_id=%s",
                        waba.waba_id,
                        phone_id,
                    )
                else:
                    raise

        phone = Phone.objects.filter(phone=normalized_phone_number).first()
        if phone:
            update_fields = []
            if phone.phone_id != phone_id:
                phone.phone_id = phone_id
                update_fields.append("phone_id")
            if phone.waba_id != waba.id:
                phone.waba = waba
                update_fields.append("waba")
            if user and not phone.owner_id:
                phone.owner = user
                update_fields.append("owner")
            if phone.type != phone_type:
                phone.type = phone_type
                update_fields.append("type")
            if registered and phone.pin != pin:
                phone.pin = pin
                update_fields.append("pin")
            if update_fields:
                phone.save(update_fields=update_fields)
        else:
            phone, _created = Phone.objects.get_or_create(
                phone_id=phone_id,
                defaults={
                    "waba": waba,
                    "owner": user,
                    "phone": normalized_phone_number,
                    "pin": pin,
                    "sms_service": True,
                    "ChatFromSms": False,
                    "type": phone_type,
                }
            )

        if user and "separator.home" in settings.INSTALLED_APPS and not phone.knot.date_end:
            from separator.home.utils import get_trial
            phone.knot.date_end = get_trial(user, "waba")
            phone.knot.save(update_fields=["date_end"])

    if (target_phone_id or target_phone_number) and not matched_target:
        target = target_phone_id or target_phone_number
        raise Exception(f"Phone {target} not found in WABA {waba.waba_id}")


@shared_task(queue='waba', **RETRY_KWARGS)
def force_sync_waba_phones(waba_id):
    waba = Waba.objects.select_related("app", "owner").get(id=waba_id)
    _onboard_waba_assets(
        waba,
        user=waba.owner,
        register=False,
        save_templates=False,
    )


@shared_task(queue='waba', **RETRY_KWARGS)
def transcribe_voice_message(
    phone_id,
    user_phone,
    media_url,
    filename,
    message_id=None,
    push_name=None,
    media_id=None,
):
    phone = None
    input_path = None
    converted_path = None
    try:
        phone = Phone.objects.select_related("waba", "waba__app", "knot").get(id=phone_id)
        crm = knot_crm.target(phone.knot)
        if not crm:
            return None
        app = phone.waba.app if phone.waba_id and phone.waba else None
        if not app or not app.openai_api_key:
            return None
        if phone.tokens <= 0:
            return None

        if media_id:
            media_info = utils.call_api(waba=phone.waba, endpoint=media_id)
            media_url = media_info.get("url") if isinstance(media_info, dict) else media_url

        media_response = utils.call_api(file_url=media_url, waba=phone.waba)
        media_response.raise_for_status()

        original_ext = os.path.splitext(filename or "")[1] or ".oga"
        with tempfile.NamedTemporaryFile(suffix=original_ext, delete=False) as input_file:
            input_path = input_file.name
            input_file.write(media_response.content)

        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as converted_file:
            converted_path = converted_file.name

        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                input_path,
                "-vn",
                "-ar",
                "16000",
                "-ac",
                "1",
                converted_path,
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        with open(converted_path, "rb") as audio_file:
            openai_base_url = settings.OPENAI_API_BASE_URL.rstrip("/")
            response = requests.post(
                f"{openai_base_url}/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {app.openai_api_key}"},
                data={"model": phone.transcribe_model},
                files={"file": ("voice.mp3", audio_file)},
                timeout=(10, 120),
            )
        response.raise_for_status()
        data = response.json()
        text = (data.get("text") or "").strip()
        if not text:
            return None

        usage = data.get("usage") or {}
        total_tokens = usage.get("total_tokens")
        if isinstance(total_tokens, int) and total_tokens > 0:
            Phone.objects.filter(id=phone.id).update(
                tokens=models.Case(
                    models.When(tokens__gte=total_tokens, then=models.F("tokens") - total_tokens),
                    default=0,
                    output_field=models.PositiveIntegerField(),
                )
            )

        return crm.send_message(
            user_phone,
            f"Transcript ({total_tokens} tokens):\n{text}",
            sync=True,
            pushName=push_name,
            message_id=f"{message_id}:transcription" if message_id else None,
        )
    except Exception as e:
        try:
            knot_crm.target(phone.knot).send_error(
                user_phone,
                f"Transcription error: {e}",
                pushName=push_name,
                message_id=f"{message_id}:transcription:error" if message_id else None,
            )
        except Exception:
            pass
        raise
    finally:
        for path in (input_path, converted_path):
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass


# https://developers.facebook.com/docs/facebook-login/guides/advanced/manual-flow/
def exchange_embedded_signup_code(request_id, app_id, include_redirect_uri=True):
    current_data = redis_client.json().get(request_id, "$")
    current_data = current_data[0]
    app = App.objects.filter(client_id=app_id).first()
    host = current_data.get("host") or app.sites.values_list("domain", flat=True).first()

    payload = {
        "client_id": app.client_id,
        "client_secret": app.client_secret,
        "code": current_data.get('code'),
    }
    if include_redirect_uri:
        payload["redirect_uri"] = f'https://{host}/waba/callback/'

    response = utils.call_api(app=app, endpoint="oauth/access_token", method="post", payload=payload)
    access_token = response.get('access_token')
    debug_token = utils.call_api(app=app, endpoint=f"debug_token?input_token={access_token}")
    token_data = debug_token.get('data', {})
    granular_scopes = token_data.get('granular_scopes', {})
    wabas = next((item['target_ids'] for item in granular_scopes if item['scope'] == 'whatsapp_business_management'), None)
    return current_data, app, access_token, wabas


def _upsert_waba(app, access_token, waba_id, owner=None, partner_app=None, subscribed=None):
    if subscribed is None:
        subscribed = app.subscribe

    updated = False
    waba, created = Waba.objects.get_or_create(
        waba_id=waba_id,
        defaults={
            'app': app,
            'partner_app': partner_app,
            'access_token': access_token,
            'owner': owner,
            'subscribed': subscribed,
        }
    )
    if not created:
        update_fields = []
        if waba.app_id != app.id:
            waba.app = app
            update_fields.append("app")
        partner_app_id = getattr(partner_app, "id", None)
        if waba.partner_app_id != partner_app_id:
            waba.partner_app = partner_app
            update_fields.append("partner_app")
        if waba.access_token != access_token:
            waba.access_token = access_token
            update_fields.append("access_token")
        owner_id = getattr(owner, "id", None)
        if waba.owner_id != owner_id:
            waba.owner = owner
            update_fields.append("owner")
        if waba.subscribed != subscribed:
            waba.subscribed = subscribed
            update_fields.append("subscribed")
        if update_fields:
            waba.save(update_fields=update_fields)
            updated = True
    return waba, created, updated


def onboard_embedded_signup_waba(app, access_token, user, waba_id, target_phone_id=None):
    waba, _created, _updated = _upsert_waba(app, access_token, waba_id, owner=user)
    _onboard_waba_assets(waba, user=user, register=app.register, target_phone_id=target_phone_id)
    return waba


@shared_task(queue='waba', **RETRY_KWARGS)
def add_popup_phone(request_id, app_id):
    current_data, app, access_token, wabas = exchange_embedded_signup_code(
        request_id,
        app_id,
        include_redirect_uri=False,
    )
    session = current_data.get("popup_session") or {}
    waba_id = session.get("waba_id")
    phone_number_id = session.get("phone_number_id")
    if not waba_id:
        raise Exception("Popup session WABA ID is missing")
    if not phone_number_id:
        raise Exception("Popup session phone number ID is missing")
    if wabas and waba_id not in wabas:
        raise Exception("Popup WABA ID is not available in exchanged token")

    user = User.objects.get(id=current_data.get('user'))
    waba = onboard_embedded_signup_waba(
        app,
        access_token,
        user,
        waba_id,
        target_phone_id=phone_number_id,
    )
    return {"waba_id": waba.waba_id, "phone_number_id": phone_number_id}


@shared_task(queue='waba', **RETRY_KWARGS)
def add_waba_phone(request_id, app_id):
    current_data, app, access_token, wabas = exchange_embedded_signup_code(request_id, app_id)
    
    if wabas:
        user = User.objects.get(id=current_data.get('user'))
        for waba_id in wabas:
            onboard_embedded_signup_waba(app, access_token, user, waba_id)


@shared_task(queue='waba', **RETRY_KWARGS)
def add_partner_waba_phone(request_id, app_id):
    current_data = redis_client.json().get(request_id, "$")
    current_data = current_data[0]
    app = App.objects.filter(client_id=app_id).first()
    partner_app = PartnerApp.objects.select_related("owner").filter(
        id=current_data.get("partner_app_id"),
        app=app,
        active=True,
    ).first()
    if not partner_app:
        raise Exception("Partner app not found")

    access_token = current_data.get("access_token")
    wabas = current_data.get("wabas") or []
    if not access_token or not wabas:
        raise Exception("Partner signup data is missing")

    waba_id = wabas[0]
    waba, created, updated = _upsert_waba(
        app,
        access_token,
        waba_id,
        owner=partner_app.owner,
        partner_app=partner_app,
        subscribed=True,
    )
    queue_subscription = not created and not updated

    _onboard_waba_assets(waba, user=partner_app.owner, register=app.register)
    if queue_subscription:
        waba_subscription.delay(waba.id)


@shared_task(queue='waba', **RETRY_KWARGS)
def hosted_partner_added(app_id, waba_id, owner_business_id):
    app = App.objects.filter(id=app_id, auth_flow=App.AuthFlow.HOSTED).first()
    if not app:
        raise Exception(f"Hosted app not found: {app_id}")
    if not waba_id or not owner_business_id:
        raise Exception(f"Hosted payload is missing waba_id or owner_business_id: {waba_id}, {owner_business_id}")

    access_token = utils.get_hosted_business_token(app, owner_business_id)
    waba, _created, _updated = _upsert_waba(app, access_token, waba_id)
    _onboard_waba_assets(waba, user=None, register=app.register)


@shared_task(queue='waba', **RETRY_KWARGS)
def add_phone_number_to_waba(waba_id, phone_number):
    waba = Waba.objects.select_related("app", "owner").filter(waba_id=waba_id).first()
    if not waba:
        raise Exception(f"WABA not found: {waba_id}")
    if not waba.app:
        raise Exception(f"App not found for WABA: {waba_id}")

    _onboard_waba_assets(
        waba,
        user=waba.owner,
        register=False,
        target_phone_number=phone_number,
        save_templates=False,
    )


@shared_task(queue='waba', **RETRY_KWARGS)
def register_phone(phone_id):
    phone = Phone.objects.select_related("waba").filter(id=phone_id).first()
    if not phone or not phone.waba:
        raise Exception(f"Phone not found or has no WABA: {phone_id}")

    payload = {
        "messaging_product": "whatsapp",
        "pin": phone.pin,
    }
    return utils.call_api(waba=phone.waba, endpoint=f"{phone.phone_id}/register", method="post", payload=payload)


def _echo_to_crm(phone, echo, error_text=None):
    """Show the sent message in the CRM chat in any case; a send error follows as a separate message."""
    crm = knot_crm.target(phone.knot)
    if not crm:
        return
    try:
        crm.send_message(**echo, sync=True)
        if error_text:
            crm.send_error(echo["client"], error_text, chat_id=echo.get("chat_id"), sync=True)
    except Exception:
        logger.exception("Failed to send CRM echo for WABA message")


def _add_timeline_comment(phone, timeline, message_id):
    crm = knot_crm.target(phone.knot)
    if not crm:
        return
    lines = [*timeline["lines"], f"id {message_id}"] if message_id else timeline["lines"]
    try:
        crm.call("crm.timeline.comment.add", {"fields": {
            "ENTITY_ID": timeline["entity_id"],
            "ENTITY_TYPE": timeline["entity_type"],
            "COMMENT": "\n".join(lines),
        }})
    except Exception:
        logger.exception("Failed to add CRM timeline comment for WABA message")


@shared_task(bind=True, queue='waba', **RETRY_KWARGS)
def send_phone_message(self, phone_id, message, crm_echo=None, followup=None, job_key=None, timeline=None):
    """job_key: a CRM widget waits for the outcome (knot.jobs). timeline: comment for the CRM timeline of a widget
    send, {"entity_id", "entity_type", "lines"}, added with the message id on success."""
    phone = Phone.objects.select_related("waba", "knot").get(id=phone_id)
    try:
        send_result = utils.send_message_from_phone(phone, message)
    except requests.RequestException as exc:
        if self.request.retries < self.max_retries:
            raise
        send_result = {"error": True, "message": str(exc)}

    send_failed = not isinstance(send_result, dict) or send_result.get("error")
    error_text = (utils.format_waba_error(send_result) or "send failed") if send_failed else None
    message_id = None
    if not send_failed:
        messages = send_result.get("messages") or []
        if messages and isinstance(messages[0], dict):
            message_id = messages[0].get("id")
    if crm_echo:
        echo = dict(crm_echo)
        echo.pop("message_id", None)
        if message_id:
            echo["message_id"] = message_id
        _echo_to_crm(phone, echo, error_text)
    if timeline and not send_failed:
        _add_timeline_comment(phone, timeline, message_id)
    if job_key:
        knot_jobs.done(job_key, error_text)
    if followup and not send_failed:
        try:
            send_phone_message.delay(phone_id, followup["message"], crm_echo=followup["crm_echo"])
        except Exception:
            logger.exception("Failed to queue follow-up WABA message")
    return send_result


# A broadcast message goes to Meta at most once. The recipient row is claimed (pending -> sending) before the
# request, so a retried or redelivered task skips a recipient that is already handled. Only a failure that shows the
# request never left us releases the claim and retries; after any other failure Meta may have accepted the message.
BROADCAST_ATTEMPTS = 3


def _request_not_sent(exc):
    """True when the request to Meta failed before it was sent, so a retry cannot duplicate the message."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    if isinstance(exc, requests.ConnectionError) and exc.args:
        return isinstance(getattr(exc.args[0], "reason", exc.args[0]), NewConnectionError)
    return False


def _save_broadcast_recipient(broadcast_id, recipient, broadcast_status=None, **fields):
    """Saves the outcome of a send that has already happened: a database failure is retried here, never the send."""
    for attempt in range(BROADCAST_ATTEMPTS):
        try:
            TemplateBroadcastRecipient.objects.filter(
                broadcast_id=broadcast_id, recipient_phone=recipient,
            ).update(**fields)
            if broadcast_status:
                TemplateBroadcast.objects.filter(id=broadcast_id).update(status=broadcast_status)
            return
        except (DatabaseError, InterfaceError):
            if attempt == BROADCAST_ATTEMPTS - 1:
                logger.exception("Broadcast %s: result for %s not saved: %s", broadcast_id, recipient, fields)
                return
            if not connection.in_atomic_block:
                connection.close_if_unusable_or_obsolete()
            time.sleep(0.5 * 2 ** attempt)


@shared_task(queue='waba_bulk', **RETRY_KWARGS)
def send_single_message(template, recipient, id, components=None, broadcast_id=None):
    # Loaded here, so call_api makes no database query that could fail after the request.
    phone = Phone.objects.select_related("waba__app__fallback_app").get(id=id)
    tmp = Template.objects.get(id=template)
    is_marketing_template = (tmp.category or "").upper() == "MARKETING"
    broadcast = None
    if broadcast_id:
        broadcast = TemplateBroadcast.objects.filter(id=broadcast_id).first()
        claimed = TemplateBroadcastRecipient.objects.filter(
            broadcast_id=broadcast_id, recipient_phone=recipient, status="pending",
        ).update(status="sending")
        if not claimed:
            # Handled by an earlier run of this task, or the broadcast was cancelled.
            logger.info("Broadcast %s: %s is not pending, not sent again", broadcast_id, recipient)
            return None
    payload = {
        "messaging_product": "whatsapp",
        "type": "template",
        "to": recipient,
        "template": {
            "name": tmp.name,
            "language": {"code": tmp.lang},
        }
    }
    if components:
        payload["template"]["components"] = components
    # A free broadcast (unpaid knot) goes without the marker, so its statuses are not processed.
    if broadcast and not broadcast.free:
        payload["biz_opaque_callback_data"] = utils.BROADCAST_CALLBACK_DATA
    endpoint = f"{phone.phone_id}/marketing_messages" if is_marketing_template else f"{phone.phone_id}/messages"
    try:
        resp = utils.call_api(waba=phone.waba, endpoint=endpoint, method="post", payload=payload)
    except TRANSIENT_ERRORS as e:
        if not broadcast_id:
            raise
        if _request_not_sent(e):
            TemplateBroadcastRecipient.objects.filter(
                broadcast_id=broadcast_id, recipient_phone=recipient, status="sending",
            ).update(status="pending")
            raise
        error = {"error": f"No answer from Meta, the message may have been delivered: {e!r}"}
        _save_broadcast_recipient(broadcast_id, recipient, "failed", status="failed", error_json=error)
        return error
    except Exception as e:
        if not broadcast_id:
            raise
        error = e.args[0] if e.args and isinstance(e.args[0], dict) else {"error": str(e)}
        _save_broadcast_recipient(broadcast_id, recipient, "failed", status="failed", error_json=error)
        return error
    if broadcast_id:
        message_id = ((resp.get("messages") or [{}])[0]).get("id")
        _save_broadcast_recipient(
            broadcast_id, recipient, "sent",
            wamid=message_id, status="sent" if message_id else "failed", error_json=None,
        )
    return resp


def _queue_broadcast_recipient(template, recipient, phone_id, components, broadcast_id):
    """Queues one recipient. A broker failure is retried here: a retry of send_message would queue them all again."""
    for attempt in range(BROADCAST_ATTEMPTS):
        try:
            return send_single_message.delay(
                template, recipient, phone_id, components=components, broadcast_id=broadcast_id,
            )
        except TRANSIENT_ERRORS as exc:
            if attempt == BROADCAST_ATTEMPTS - 1:
                logger.exception("Broadcast %s: %s not queued", broadcast_id, recipient)
                if broadcast_id:
                    _save_broadcast_recipient(broadcast_id, recipient, status="failed",
                                              error_json={"error": f"Not queued: {exc!r}"})
                return None
            time.sleep(0.5 * 2 ** attempt)


@shared_task(queue='waba_bulk', **RETRY_KWARGS)
def send_message(template, recipients, id, components=None, broadcast_id=None):
    # A CSV broadcast keeps each recipient's components with the recipient; components holds the shared ones.
    own_components = {}
    if broadcast_id:
        own_components = dict(TemplateBroadcastRecipient.objects.filter(
            broadcast_id=broadcast_id, components__isnull=False,
        ).values_list("recipient_phone", "components"))
    task_ids = []
    for recipient in recipients:
        task = _queue_broadcast_recipient(template, recipient, id, own_components.get(recipient, components),
                                          broadcast_id)
        if task:
            task_ids.append({"recipient": recipient, "task_id": task.id})
    return {
        "scheduled": len(task_ids),
        "tasks": task_ids,
    }

@shared_task(queue='waba')
def send_default_template(phone_id, recipient_fields, text, error_code, host=None):
    from separator.users.models import Message

    phone = Phone.objects.select_related("waba", "knot__line__connector").filter(id=phone_id).first()
    if not phone or not phone.waba_id:
        return {"status": "skipped", "reason": "phone not found"}
    default_template = Template.objects.filter(waba=phone.waba, default=True).first()
    if not default_template:
        return {"status": "skipped", "reason": "default template not found"}

    payload = {
        "messaging_product": "whatsapp",
        **recipient_fields,
        "type": "template",
        "template": {
            "name": default_template.name,
            "language": {"code": default_template.lang},
            "components": [
                {
                    "type": "body",
                    "parameters": utils._build_fallback_body_parameters(
                        default_template,
                        utils._sanitize_template_param_text(text),
                    ),
                }
            ],
        },
    }
    try:
        resp = utils.call_api(waba=phone.waba, endpoint=f"{phone.phone_id}/messages", method="post", payload=payload)
    except Exception as e:
        resp = {"error": True, "message": str(e)}

    user_identy = recipient_fields.get("to") or recipient_fields.get("recipient")
    crm = knot_crm.target(phone.knot)
    if user_identy and crm and (not phone.skip_errors or "error" not in resp):
        if "error" in resp:
            msg = f"[color=#ff0000]Error occurred: {resp}[/color]"
        else:
            msg = f"[color=#00ff00]The message was sent using the default template due to error {error_code}[/color]"
            message_obj = Message.objects.filter(sites__domain=host, code="default_template").first() if host else None
            if message_obj:
                msg = f"[color=#00ff00]{message_obj.message} {error_code}[/color]"
        crm.send_message(user_identy, msg, manager_id=0)
    return resp


@shared_task(queue='waba', **RETRY_KWARGS)
def call_management(id):
    phone = Phone.objects.filter(id=id).first()
    if phone and phone.type == "app":
        return {"status": "skipped", "reason": "app phone"}

    payload = {
        "calling": {
            "status": phone.calling,
            "srtp_key_exchange_protocol": phone.srtp_key_exchange_protocol,
            "callback_permission_status": phone.callback_permission_status,
            "sip": {
                "status": phone.sip_status,
                "servers": [
                    {
                        "hostname": phone.sip_hostname,
                        "port": phone.sip_port
                    }
                ]
            } if phone.sip_status == "enabled" else {"status": phone.sip_status},
            "audio": {
                "additional_codecs": ["PCMA", "PCMU"] if phone.additional_codecs else []
            }
        }
    }
    try:
        resp = utils.call_api(waba=phone.waba, endpoint=f"{phone.phone_id}/settings", method="post", payload=payload)
        try:
            if phone.calling == "enabled" and phone.sip_status == "enabled":
                sip_cred =utils.call_api(waba=phone.waba, endpoint=f"{phone.phone_id}/settings?include_sip_credentials=true")
                calling_data = sip_cred.get("calling", {})
                sip_servers = calling_data.get("sip", {}).get("servers", [])

                matched_server = None
                for server in sip_servers:
                    if (
                        server.get("hostname") == phone.sip_hostname
                        and str(server.get("port")) == str(phone.sip_port)
                    ):
                        matched_server = server
                        break

                if not matched_server:
                    matched_server = next((server for server in sip_servers if server.get("sip_user_password")), None)

                sip_password = matched_server.get("sip_user_password") if matched_server else None
                if not sip_password:
                    raise Exception({"error": "SIP password not found", "settings": sip_cred})

                phone.sip_user_password = sip_password
                phone.save(update_fields=["sip_user_password"])

            return resp

        except ValueError:
            raise

    except TRANSIENT_ERRORS:
        raise
    except Exception as e:
        raw_error = e.args[0] if e.args else None
        raise Exception(raw_error or str(e)) from e


@shared_task(queue='waba', **RETRY_KWARGS)
def waba_subscription(waba_id):
    waba = Waba.objects.select_related("app", "partner_app").filter(id=waba_id).first()
    if not waba or not waba.app:
        return
    if not waba.app.subscribe and not waba.subscribed:
        return {"status": "skipped", "reason": "app subscription disabled"}

    method = "post" if waba.subscribed else "delete"
    payload = None
    if method == "post" and waba.partner_app_id and waba.partner_app.active:
        payload = {
            "override_callback_uri": waba.partner_app.webhook_url,
            "verify_token": waba.partner_app.verify_token,
        }
    return utils.call_api(waba=waba, endpoint=f"{waba.waba_id}/subscribed_apps", method=method, payload=payload)


@shared_task(queue='waba', **RETRY_KWARGS)
def fallback_subscription(waba_id, primary_app_id, fallback_app_id, subscribe=True):
    waba = Waba.objects.prefetch_related("phones").filter(id=waba_id, app_id=primary_app_id).first()
    primary_app = App.objects.filter(id=primary_app_id).first()
    fallback_app = App.objects.filter(id=fallback_app_id).first()
    if not waba or not primary_app or not fallback_app:
        return
    if not waba.subscribed:
        return {"status": "skipped", "reason": "waba subscription disabled"}

    if subscribe and primary_app.fallback_app_id != fallback_app_id:
        return {"status": "skipped", "reason": "fallback changed"}
    if not subscribe and primary_app.fallback_app_id == fallback_app_id:
        return {"status": "skipped", "reason": "fallback active"}

    method = "post" if subscribe else "delete"
    result = utils.call_api(
        app=fallback_app,
        endpoint=f"{waba.waba_id}/subscribed_apps",
        method=method,
    )
    for phone in waba.phones.filter(calling="enabled"):
        call_management.delay(phone.id)
    return result


@shared_task(queue='waba', **RETRY_KWARGS)
def delete_template(template_id, owner_id=None):
    template = Template.objects.select_related("waba").filter(id=template_id).first()
    if not template:
        return {
            "status": "not_found",
            "template_id": template_id,
        }

    if owner_id and template.waba.owner_id != owner_id:
        raise Exception(f"Template {template_id} does not belong to user {owner_id}")

    remote_result = utils.delete_template_remote(template)
    if isinstance(remote_result, dict) and remote_result.get("error"):
        raise Exception(str(remote_result))

    template.delete()
    return remote_result

# https://developers.facebook.com/docs/marketing-api/conversions-api/business-messaging/#ads-that-click-to-whatsapp
@shared_task(queue='waba', **RETRY_KWARGS)
def send_ctwa_conversion(ctwa_id, event="Purchase", custom_data=None):
    try:
        ctwa = Ctwa.objects.select_related('waba').get(id=ctwa_id)
    except Ctwa.DoesNotExist:
        raise Exception(f"Ctwa with id {ctwa_id} does not exist")
        
    waba = ctwa.waba
    
    if not waba.dataset:
        try:
            resp = utils.call_api(waba=waba, endpoint=f"{waba.waba_id}/dataset", method="post", payload={})
            dataset_id = None
            if isinstance(resp, dict):
                if 'data' in resp and isinstance(resp['data'], list) and len(resp['data']) > 0:
                    dataset_id = resp['data'][0].get('id')
                elif 'id' in resp:
                    dataset_id = resp['id']
            
            if dataset_id:
                waba.dataset = int(dataset_id)
                waba.save(update_fields=['dataset'])
            else:
                raise Exception(f"Dataset for WABA {waba.waba_id} was not returned by Facebook")
        except TRANSIENT_ERRORS:
            raise
        except Exception:
            raise

    if custom_data is None:
        custom_data = {
            "currency": "USD",
            "value": 0,
        }
        
    payload = {
        "data": [
            {
                "event_name": event,
                "event_time": int(time.time()),
                "action_source": "business_messaging",
                "messaging_channel": "whatsapp",
                "user_data": {
                    "whatsapp_business_account_id": waba.waba_id,
                    "ctwa_clid": ctwa.clid
                },
                "custom_data": custom_data
            }
        ],
        "partner_agent": waba.app.name if waba.app else "separator.biz"
    }
    
    try:
        resp = utils.call_api(waba=waba, endpoint=f"{waba.dataset}/events", method="post", payload=payload)
        CtwaEvents.objects.create(
            ctwa=ctwa,
            date=timezone.now(),
            event=event,
        )
        # ctwa.delete()
        return resp
    except TRANSIENT_ERRORS:
        raise
    except Exception:
        raise


@shared_task(queue='waba', **RETRY_KWARGS)
def prepare_code_message(phone_id, code, recipient_field, crm_echo, uploaded_media=None):
    from separator.waba.models import Interactive
    from separator.waba.outbound import parse_interactive_code, parse_template_code

    phone = Phone.objects.select_related("waba", "knot").get(id=phone_id)
    try:
        if code.startswith("template+"):
            media_header = False
            if uploaded_media:
                template_id = code.split("+", 2)[1]
                template = Template.objects.filter(id=template_id).first()
                media_header = bool(template) and template.header_format == uploaded_media["type"].upper()
                if media_header:
                    code_parts = code.split("+", 2)
                    if len(code_parts) > 2:
                        params = [item for item in code_parts[2].split("|") if not item.strip().startswith("file_link:")]
                        code = "+".join(code_parts[:2]) + ("+" + "|".join(params) if params else "")
            content = parse_template_code(code, phone=phone)
        elif code.startswith("interactive+"):
            media_header = bool(uploaded_media) and Interactive.objects.filter(
                id=code.split("+", 2)[1], type__in={"button", "cta_url"},
            ).exists()
            content = parse_interactive_code(code, phone=None if media_header else phone)
        else:
            raise ValueError("Invalid message code")
    except TRANSIENT_ERRORS:
        raise
    except Exception as exc:
        _echo_to_crm(phone, dict(crm_echo), str(exc))
        return None

    followup = None
    if uploaded_media:
        media_type = uploaded_media["type"]
        media = {"id": uploaded_media["id"]}
        if media_type == "document":
            media["filename"] = uploaded_media["filename"]
        attachment = {"url": uploaded_media["url"], "name": uploaded_media["filename"]}
        if media_header:
            echo = dict(crm_echo)
            echo["attachments"] = [attachment]
            crm_echo = echo
            if content["type"] == "template":
                components = content["template"].setdefault("components", [])
                components.insert(0, {"type": "header", "parameters": [{"type": media_type, media_type: media}]})
            else:
                content["interactive"]["header"] = {"type": media_type, media_type: media}
        else:
            file_echo = dict(crm_echo)
            file_echo["text"] = uploaded_media["echo_text"]
            file_echo["attachments"] = [attachment]
            followup = {
                "message": {"messaging_product": "whatsapp", **recipient_field, "type": media_type, media_type: media},
                "crm_echo": file_echo,
            }

    message = {"messaging_product": "whatsapp", **recipient_field, **content}
    return send_phone_message.delay(phone_id, message, crm_echo=crm_echo, followup=followup).id


@shared_task(queue='waba', **RETRY_KWARGS)
def finish_web_call(call_id):
    """A softphone call is over: announce it to subscribers once (separator.waba.softphone.finish)."""
    from .softphone import finish

    return finish(call_id)


@shared_task(queue='waba', **RETRY_KWARGS)
def check_web_call_alive(call_id):
    """A softphone closed during an answered call: end the call if no softphone holds it any more."""
    from .softphone import drop_if_lost

    result = drop_if_lost(call_id)
    if result["status"] == "terminated":
        finish_web_call.delay(call_id)
    return result


@shared_task(queue='waba', **RETRY_KWARGS)
def ring_web_call_all(call_id):
    """The operators who rang first did not answer in time (separator.waba.softphone.ring_all)."""
    from .softphone import ring_all

    return ring_all(call_id)
