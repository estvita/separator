"""WABA side of CRM -> WhatsApp delivery: message building, commands, send errors."""

import logging
import os
import re
import uuid
from urllib.parse import unquote

import requests
from django.db.models import Q

from separator.users.models import Message

import separator.waba.utils as waba
from separator.waba.models import Ctwa, Interactive
from separator.waba.retry import TRANSIENT_ERRORS

logger = logging.getLogger("django")

WABA_IMAGE_MAX_SIZE = 5 * 1024 * 1024
WABA_MEDIA_MAX_SIZE = 16 * 1024 * 1024
WABA_DOCUMENT_MAX_SIZE = 100 * 1024 * 1024

WABA_IMAGE_MIME_TYPES = {"image/jpeg", "image/png"}
WABA_AUDIO_MIME_TYPES = {"audio/aac", "audio/amr", "audio/mpeg", "audio/mp4"}
WABA_VIDEO_MIME_TYPES = {"video/3gpp", "video/mp4"}
WABA_STREAM_UPLOAD_ATTEMPTS = 3

# "tariff expired" in the text: reported even to a number with skip_errors, never retried (is_tariff_expired_error).
FILES_NOT_SENT = "tariff expired: files are not sent, only text"
# The operator name Bitrix24 puts before the text of an open line message.
OPERATOR_PREFIX = re.compile(r"^\s*\[b\][^\[\]\r\n]+:\[/b\]\s*(?:\[br\]\s*)*")


def _normalize_phone_value(value):
    if not value:
        return []
    digits = re.sub(r"\D", "", str(value))
    return [f"+{digits}", digits] if digits else []


def _is_waba_bsuid(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Z]{2}\.(?:ENT\.)?\d+", value) is not None


def _waba_recipient_fields(value):
    if _is_waba_bsuid(value):
        return {"recipient_type": "individual", "recipient": value}
    return {"to": value}


def _parse_file_size(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _get_waba_file_type(file):
    mime_type = (file.get("mime") or "").split(";", 1)[0].strip().lower()
    file_size = _parse_file_size(file.get("size"))

    if file_size is not None and file_size > WABA_DOCUMENT_MAX_SIZE:
        return "link"

    if mime_type in WABA_IMAGE_MIME_TYPES and (file_size is None or file_size <= WABA_IMAGE_MAX_SIZE):
        return "image"

    if mime_type in WABA_AUDIO_MIME_TYPES and (file_size is None or file_size <= WABA_MEDIA_MAX_SIZE):
        return "audio"

    if mime_type in WABA_VIDEO_MIME_TYPES and (file_size is None or file_size <= WABA_MEDIA_MAX_SIZE):
        return "video"

    return "document"


def _upload_waba_file_with_retries(phone, file):
    last_result = None
    for attempt in range(1, WABA_STREAM_UPLOAD_ATTEMPTS + 1):
        logger.info(
            "B24->WABA file streaming upload attempt %s/%s: %s %s",
            attempt,
            WABA_STREAM_UPLOAD_ATTEMPTS,
            file.get("name"),
            file.get("link"),
        )
        last_result = waba.upload_media_url_for_phone(
            phone,
            file["link"],
            file["name"],
            source_url=file["link"],
            mime_type=file.get("mime"),
            allowed_origin=file.get("allowed_origin"),
        )
        if last_result and "id" in last_result:
            return last_result
    return last_result


def handle_waba_send_error(task, send_result, crm, client, phone, message=None):
    if "error" not in (send_result or {}):
        return False

    if message and message.get("type") == "text":
        try:
            if waba.queue_default_template_fallback(
                phone,
                _waba_recipient_fields(client),
                (message.get("text") or {}).get("body"),
                waba.extract_error_data(send_result),
                crm.site_domain if crm else None,
            ):
                return True
        except Exception:
            logger.exception("Failed to queue WABA default template fallback")

    if waba.is_tariff_expired_error(send_result) or not waba.is_retry_enabled_for_error(send_result):
        if crm:
            waba.send_waba_error(crm, client, send_result, phone=phone)
        return True

    if task.request.retries >= task.max_retries and crm:
        waba.send_waba_error(crm, client, send_result, phone=phone)

    raise_waba_send_error(send_result)


def raise_waba_send_error(send_result):
    if not waba.is_retry_enabled_for_error(send_result):
        raise waba.WabaNonRetryableError(send_result)
    raise requests.RequestException(send_result)



def _get_hashtag_interactive(text, crm):
    hashtag = (text or "").strip()
    if not hashtag or not crm or not crm.portal:
        return None
    return (
        Interactive.objects
        .filter(hashtag=hashtag)
        .filter(Q(portal=crm.portal) | Q(**{"global": True}))
        .order_by("-global", "name")
        .first()
    )


def _build_file_header_component(file_url, upload_phone=None):
    if not file_url:
        return None
    waba.validate_media_url(file_url)

    file_type = ""
    file_headers = None
    try:
        with waba.request_media_url(file_url, method="HEAD", timeout=10) as response:
            file_headers = response.headers
            file_type = file_headers.get("Content-Type", "")
    except ValueError:
        raise
    except Exception:
        file_type = ""

    if file_type.startswith("image/"):
        waba_file_type = "image"
    elif file_type.startswith("video/"):
        waba_file_type = "video"
    elif file_type == "application/pdf" or file_url.lower().endswith(".pdf"):
        waba_file_type = "document"
    else:
        waba_file_type = "document"

    uploaded_id = None
    filename = "file"
    if waba_file_type == "document":
        filename = "file.pdf"
        if file_headers:
            cd = file_headers.get("Content-Disposition", "")
            m = re.search(r"filename\*=utf-8''(.+)", cd)
            if m:
                filename = unquote(m.group(1))
            else:
                m = re.search(r'filename="(.+?)"', cd)
                if m:
                    filename = m.group(1)
    else:
        ext = file_type.split("/")[-1] if file_type and "/" in file_type else "bin"
        filename = f"file.{ext}"

    if upload_phone:
        try:
            with waba.request_media_url(file_url, timeout=30) as response:
                if response.status_code == 200:
                    media_content = waba.read_limited_media(response.iter_content(chunk_size=256 * 1024))
                    up_res = waba.upload_media_for_phone(
                        upload_phone,
                        media_content,
                        file_type,
                        filename,
                        source_url=file_url,
                    )
                    if up_res and "id" in up_res:
                        uploaded_id = up_res["id"]
        except ValueError:
            raise
        except Exception:
            pass
            
    file_param = {"type": waba_file_type}
    if uploaded_id:
        file_param[waba_file_type] = {"id": uploaded_id}
    else:
        file_param[waba_file_type] = {"link": file_url}

    if waba_file_type == "document":
        file_param[waba_file_type]["filename"] = filename

    return {
        "type": "header",
        "parameters": [file_param],
    }


def _parse_shortcode_params(payload: str) -> dict:
    params = {}
    position = 1
    for segment in (payload or "").split("|"):
        item = segment.strip()
        if not item:
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_.-]*):(.*)$", item, re.S)
        if match:
            params[match.group(1)] = match.group(2).strip() or "-"
        else:
            params[f"param{position}"] = item
            position += 1
    return params


def _render_interactive_value(value, params):
    if isinstance(value, str):
        return re.sub(
            r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}",
            lambda match: str(params.get(match.group(1), "-")),
            value,
        )
    if isinstance(value, list):
        return [_render_interactive_value(item, params) for item in value]
    if isinstance(value, dict):
        return {
            key: _render_interactive_value(item, params)
            for key, item in value.items()
        }
    return value


def _build_interactive_header(header, phone=None):
    if not header:
        return None
    header_type = header.get("type")
    value = header.get("value")
    if not header_type or not value:
        return None
    if header_type == "text":
        return {"type": "text", "text": value}
    if header_type in {"image", "video", "document"}:
        waba.validate_media_url(value)
        if phone:
            try:
                with waba.request_media_url(value, timeout=(10, 60)) as response:
                    if response.status_code == 200:
                        media_content = waba.read_limited_media(response.iter_content(chunk_size=256 * 1024))
                        filename = os.path.basename(value.split("?", 1)[0]) or "file"
                        upload = waba.upload_media_for_phone(
                            phone,
                            media_content,
                            response.headers.get("Content-Type", "application/octet-stream"),
                            filename,
                            source_url=value,
                        )
                        media_id = upload.get("id") if isinstance(upload, dict) else None
                        if media_id:
                            return {"type": header_type, header_type: {"id": media_id}}
            except ValueError:
                raise
            except Exception as e:
                logger.error(f"Interactive media upload failed: {e}")
        return {"type": header_type, header_type: {"link": value}}
    return None


def parse_interactive_code(code: str, phone=None) -> dict:
    parts = code.split("+", 2)
    if len(parts) < 2 or parts[0] != "interactive":
        raise ValueError("Invalid interactive code")

    try:
        message_id = uuid.UUID(parts[1].strip())
    except Exception:
        raise ValueError("Invalid interactive message ID")

    from separator.waba.models import Interactive

    interactive_message = Interactive.objects.filter(id=message_id).first()
    if not interactive_message:
        raise ValueError("Interactive message not found")

    params = _parse_shortcode_params(parts[2] if len(parts) > 2 else "")
    payload = _render_interactive_value(interactive_message.payload or {}, params)
    interactive_type = interactive_message.type

    interactive = {"type": interactive_type}
    header = _build_interactive_header(payload.get("header"), phone=phone)
    if header and interactive_type not in {"voice_call", "call_permission_request"}:
        interactive["header"] = header
    if payload.get("body"):
        interactive["body"] = {"text": payload["body"]}
    if payload.get("footer") and interactive_type not in {"voice_call", "call_permission_request"}:
        interactive["footer"] = {"text": payload["footer"]}

    if interactive_type == "button":
        buttons = []
        for button in payload.get("buttons", []):
            buttons.append({
                "type": "reply",
                "reply": {
                    "id": button.get("id"),
                    "title": button.get("title"),
                },
            })
        interactive["action"] = {"buttons": buttons}

    elif interactive_type == "list":
        interactive["action"] = {
            "button": payload.get("button"),
            "sections": payload.get("sections", []),
        }

    elif interactive_type == "cta_url":
        interactive["action"] = {
            "name": "cta_url",
            "parameters": {
                "display_text": payload.get("display_text"),
                "url": payload.get("url"),
            },
        }

    elif interactive_type == "voice_call":
        parameters = {}
        if payload.get("display_text"):
            parameters["display_text"] = payload.get("display_text")
        if payload.get("ttl_minutes"):
            parameters["ttl_minutes"] = payload.get("ttl_minutes")
        if payload.get("call_payload"):
            parameters["payload"] = payload.get("call_payload")
        interactive["action"] = {"name": "voice_call"}
        if parameters:
            interactive["action"]["parameters"] = parameters

    elif interactive_type == "call_permission_request":
        interactive["action"] = {"name": "call_permission_request"}

    else:
        raise ValueError("Unsupported interactive message type")

    return {
        "type": "interactive",
        "interactive": interactive,
    }


def parse_template_code(code: str, phone=None) -> dict:
    try:
        # New shortcode format: template+<template_id>+param1:value1|param2:value2
        # Lookup template in DB by id and build parameters against saved template schema.
        new_parts = code.split("+", 2)
        if len(new_parts) >= 2 and new_parts[0] == "template":
            template_id = new_parts[1].strip()
            if template_id:
                from separator.waba.models import Template  # local import to avoid circular import

                template = Template.objects.filter(id=template_id).first()
                if template:
                    payload = new_parts[2] if len(new_parts) > 2 else ""

                    expected_names = {name.strip() for part in template.parts for name, _example in part["named"]}
                    search_names = expected_names | {"button_param", "file_link"}

                    shortcode_pairs = {}
                    positional_values = []
                    button_param = None
                    file_url = None

                    raw_segments = payload.split("|") if payload else []
                    for segment in raw_segments:
                        item = segment.strip()
                        if not item:
                            continue

                        matched_name = None
                        for name in search_names:
                            token = name + ":"
                            if item.startswith(token):
                                matched_name = name
                                value = item[len(token):].strip()
                                break

                        if not matched_name:
                            positional_values.append(item)
                            continue

                        if matched_name == "button_param":
                            button_param = value or "-"
                        elif matched_name == "file_link":
                            file_url = value
                        else:
                            shortcode_pairs[matched_name] = value or "-"

                    def _value_for_named(name):
                        value = shortcode_pairs.get(name)
                        return value if value else "-"

                    def _value_for_pos(position):
                        for key in (str(position), f"param{position}", f"p{position}"):
                            value = shortcode_pairs.get(key)
                            if value:
                                return value
                        if positional_values:
                            return positional_values.pop(0)
                        return "-"

                    message = {
                        "type": "template",
                        "template": {
                            "name": template.name,
                            "language": {"code": template.lang},
                        },
                    }
                    components = []

                    for part in template.parts:
                        if part["type"] == "BODY" or (part["type"] == "HEADER" and part["format"] == "TEXT"):
                            params = [
                                {"type": "text", "parameter_name": name, "text": _value_for_named(name)}
                                for name, _example in part["named"]
                            ] + [
                                {"type": "text", "text": _value_for_pos(position)}
                                for position in range(1, len(part["positional"]) + 1)
                            ]
                            if params:
                                components.append({"type": part["type"].lower(), "parameters": params})

                        # Only the first URL button with a parameter is filled; static URL buttons take none.
                        button = next((item for item in part["buttons"] if item["dynamic"]), None)
                        if button:
                            components.append(
                                {
                                    "type": "button",
                                    "sub_type": "url",
                                    "index": str(button["index"]),
                                    "parameters": [{"type": "text", "text": button_param or _value_for_pos(1)}],
                                }
                            )

                    file_component = _build_file_header_component(file_url, upload_phone=phone)
                    if file_component:
                        components.insert(0, file_component)

                    if components:
                        message["template"]["components"] = components
                    return message

        # LEGACY shortcode format: template+<template_name>+<lang>+<payload>
        # Keep existing behavior unchanged for backward compatibility.
        parts = code.split("+", 3)
        if len(parts) < 3:
            raise ValueError("Invalid message body format")

        _, template_name, language = parts[:3]
        payload = parts[3] if len(parts) > 3 else ""

        params = []
        file_url = None
        button_param = None

        # Normalize separators for file_link and button_param to |
        # This handles cases like: param1|param2+file_link:http...
        # The + before file_link becomes |
        payload = re.sub(r'\s*[+|]\s*(?=(file_link:|button_param:))', '|', payload)

        # Handle case where file_link is followed by + and text (legacy format)
        # e.g. file_link:http://url + text -> file_link:http://url|text
        # We assume URLs don't contain spaces.
        payload = re.sub(r'(file_link:[^+\s]+)\s*\+\s*', r'\1|', payload)

        # Handle case where button_param is followed by + and text (legacy format)
        # e.g. button_param:code=123+text -> button_param:code=123|text
        # We assume button params don't contain spaces or + as part of the value in this context.
        # Use simple greedy match until + since valid button params are usually alphanumeric/symbols without +.
        payload = re.sub(r'(button_param:[^+\s]+)\s*\+\s*', r'\1|', payload)

        # Split by | to get all segments, keeping empty ones to preserve parameter count
        if not payload:
            raw_segments = []
        else:
            raw_segments = payload.split('|')
        segments = []
        for s in raw_segments:
            s_stripped = s.strip()
            # If segment is empty, use a placeholder to avoid "parameter count mismatch" error.
            if not s_stripped:
                segments.append("-")
            else:
                segments.append(s_stripped)

        for p in segments:
            if p.startswith('file_link:'):
                file_url = p[len('file_link:'):]
            elif p.startswith('button_param:'):
                button_param = p[len('button_param:'):]
            else:
                # Regular numbered parameter. Clean it for WhatsApp API constraints.
                # Remove newlines/tabs and limit spaces to max 3 consecutive.
                p = re.sub(r'[\r\n\t]+', ' ', p)
                p = re.sub(r'\s{4,}', '   ', p)
                params.append(p)

        message = {
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language},
            },
        }
        components = []
        file_component = _build_file_header_component(file_url, upload_phone=phone)
        if file_component:
            components.append(file_component)
        body_parameters = []
        for p in params:
            body_parameters.append({"type": "text", "text": p})
        if body_parameters:
            components.append({
                "type": "body",
                "parameters": body_parameters
            })
        if button_param:
            components.append({
                "type": "button",
                "sub_type": "url",
                "index": "0",
                "parameters": [
                    {"type": "text", "text": button_param}
                ]
            })
        if components:
            message["template"]["components"] = components
        return message
    except ValueError as e:
        raise ValueError(f"Invalid template code {code}: {e}")


def parse_block_command(command: str, phone, chat, crm=None, chat_id=None) -> dict:
    if not phone or not phone.waba or not phone.phone_id:
        raise Exception("phone not found")

    endpoint = f"{phone.phone_id}/block_users"
    payload = {
        "messaging_product": "whatsapp",
        "block_users": [
            {
                "user": re.sub(r'\D', '', str(chat or "")),
            }
        ],
    }
    method = "post" if command == "#wa_block" else "delete"
    result = waba.call_api(waba=phone.waba, endpoint=endpoint, method=method, payload=payload)
    if crm and chat_id:
        crm.chat_notice(chat_id, str(result))
    return result


def _format_wa_command_error(result):
    error_data = waba.extract_error_data(result)
    if error_data:
        try:
            error_obj = waba.save_error_data(error_data)
        except Exception:
            error_obj = None
        if error_obj and not error_obj.original:
            custom_text = "\n".join(str(part) for part in (error_obj.message, error_obj.details) if part)
            if custom_text:
                return custom_text
        details = error_data.get("error_data") or {}
        details = details.get("details") if isinstance(details, dict) else ""
        provider_text = "\n".join(
            str(part) for part in (error_data.get("message") or error_data.get("title"), details) if part
        )
        if provider_text:
            return provider_text
    if isinstance(result, dict):
        if isinstance(result.get("error"), str) and result["error"]:
            return result["error"]
        if result.get("message"):
            return str(result["message"])
    return "WABA command failed."


def _wa_command_exception_text(error):
    detail = error.args[0] if error.args else None
    if isinstance(detail, dict):
        return _format_wa_command_error(detail)
    parsed_error = waba.extract_error_data({"message": str(error)})
    if parsed_error:
        return _format_wa_command_error({"error": parsed_error})
    return str(error)


def parse_ai_command(phone, chat, crm=None, chat_id=None) -> dict:
    if not phone or not phone.waba or not phone.phone_id:
        raise ValueError("WABA phone not found")
    chat = str(chat or "").strip()
    if not chat:
        raise ValueError("WhatsApp recipient not found")

    if _is_waba_bsuid(chat):
        recipient = {"recipient": chat}
    elif re.fullmatch(r"\+?[1-9]\d{6,14}", chat):
        recipient = {"to": chat}
    else:
        raise ValueError("Unsupported WhatsApp recipient")
    _, access_token = waba.get_api_credentials(waba=phone.waba)
    response = requests.post(
        f"https://api.facebook.com/business/whatsapp/phone_numbers/{phone.phone_id}/thread_control",
        headers={"Authorization": f"Bearer {access_token}"},
        json={
            "messaging_product": "whatsapp",
            "action": "pass",
            "control_pass": {"target_role": "ai_agent"},
            **recipient,
        },
        timeout=(10, 60),
    )
    try:
        result = response.json()
    except ValueError:
        result = {}
    if response.status_code != 200:
        error_result = result or {"error": {"message": f"Meta Thread Control returned HTTP {response.status_code}"}}
        raise ValueError(_format_wa_command_error(error_result))

    if crm and chat_id:
        site_id = crm.site_id
        message = (
            Message.objects.filter(code="waba_ai_passed", sites__id=site_id)
            .values_list("message", flat=True)
            .first()
            if site_id else None
        )
        crm.chat_notice(chat_id, message or "Conversation handed back to Meta Business Agent.")
    return result


def dispatch_wa_command(command, phone, chat, crm=None, chat_id=None):
    if command == "#wa_ai":
        return parse_ai_command(phone, chat, crm, chat_id)
    if command in ("#wa_block", "#wa_unblock"):
        return parse_block_command(command, phone, chat, crm, chat_id)
    raise ValueError(f"Unsupported WABA command: {command}")


def _extract_wa_command(body):
    body = str(body or "").replace("[br]", "\n")
    body = re.sub(r"\[/?[a-zA-Z*][a-zA-Z0-9*]*\]|\[[a-zA-Z0-9\s]+=[^\]]+\]", "", body).strip()
    match = re.fullmatch(r"(?:[^:\r\n]{1,100}:\s*)?(#wa_[a-zA-Z0-9_]+)", body, re.I)
    return match.group(1).lower() if match else ""




def _file_message(file, uploaded_id, caption, file_as_url):
    waba_file_type = _get_waba_file_type(file)
    if waba_file_type == "link":
        link = file.get("source_link") or file.get("link") or file.get("download_link") or ""
        body = "\n".join(part for part in [file.get("name"), file.get("sizef"), link] if part)
        if caption:
            body = f"{caption}\n{body}" if body else caption
        return {"type": "text", "text": {"body": body}}

    if not uploaded_id and not file_as_url:
        logger.info("CRM->WABA file fallback as URL: %s %s", file.get("name"), file.get("link"))
    media = {"id": uploaded_id} if uploaded_id else {"link": file["link"]}
    if waba_file_type == "document":
        media["filename"] = file["name"]
    if caption and waba_file_type != "audio":
        media["caption"] = caption
    return {"type": waba_file_type, waba_file_type: media}


def _upload_file(phone, file, file_as_url):
    if _get_waba_file_type(file) == "link" or file_as_url:
        return None
    try:
        up_res = _upload_waba_file_with_retries(phone, file)
        if up_res and "id" in up_res:
            return up_res["id"]
        logger.info("CRM->WABA file upload failed: %s %s", file.get("name"), up_res)
    except Exception as e:
        logger.error(f"Upload failed: {e}")
    return None


def build_message(phone, crm, client, text, extra=None):
    """WhatsApp payload for CRM text: template+/interactive+ codes, #hashtag interactive or plain text."""
    message = {"messaging_product": "whatsapp", **(extra or {}), **_waba_recipient_fields(client)}
    if "template+" in text:
        message.update(parse_template_code(text[text.index("template+"):], phone=phone))
    elif "interactive+" in text:
        message.update(parse_interactive_code(text[text.index("interactive+"):], phone=phone))
    elif hashtag_interactive := _get_hashtag_interactive(text, crm):
        message.update(parse_interactive_code(f"interactive+{hashtag_interactive.id}", phone=phone))
    else:
        message["type"] = "text"
        message["text"] = {"body": text}
    return message


def _report_message_error(crm, client, phone, error):
    """The CRM text cannot become a WhatsApp message (a wrong shortcode or file link): tell the client in the CRM.
    A retry gives the same error, so the task ends normally with this result."""
    logger.warning("CRM->WABA message for %s was not built: %s", client, error, exc_info=error)
    result = {"error": str(error), "message": str(error)}
    if crm:
        waba.send_waba_error(crm, client, result, phone=phone)
    return result


def send_from_crm(task, phone, crm, msg):
    """Deliver an operator message from the CRM open line to WhatsApp.

    msg keys: client, chat_id, text, raw_text, shortcode_text, files, crm_user_id.
    """
    client = msg["client"]
    text = msg["text"]
    files = msg["files"]
    command_text = _extract_wa_command(msg["raw_text"])

    if not files and command_text:
        try:
            return dispatch_wa_command(command_text, phone, client, crm, msg["chat_id"])
        except Exception as e:
            error_text = _wa_command_exception_text(e)
            if msg["chat_id"]:
                crm.chat_notice(msg["chat_id"], f"[color=#ff0000]{error_text}[/color]")
            return {"error": True, "message": error_text}

    files_left_out = None
    if files and phone.knot.hitchhiker_text():
        files_left_out = {"error": FILES_NOT_SENT, "message": FILES_NOT_SENT}
        files = []
        if not OPERATOR_PREFIX.sub("", msg["raw_text"] or "").strip():
            waba.send_waba_error(crm, client, files_left_out, phone=phone)
            return files_left_out

    message = {
        "messaging_product": "whatsapp",
        "biz_opaque_callback_data": {"bitrix_user_id": msg["crm_user_id"]},
        **_waba_recipient_fields(client),
    }

    shortcode_text = msg["shortcode_text"]
    try:
        if shortcode_text.startswith("template+"):
            message.update(parse_template_code(shortcode_text, phone=phone))
        elif shortcode_text.startswith("interactive+"):
            message.update(parse_interactive_code(shortcode_text, phone=phone))
        elif hashtag_interactive := _get_hashtag_interactive(text, crm):
            message.update(parse_interactive_code(f"interactive+{hashtag_interactive.id}", phone=phone))
        elif not files and text:
            message["type"] = "text"
            message["text"] = {"body": text}
    except TRANSIENT_ERRORS:
        raise
    except Exception as e:
        return _report_message_error(crm, client, phone, e)

    if not files:
        send_result = waba.send_message_from_phone(phone, message)
        handle_waba_send_error(task, send_result, crm, client, phone, message=message)
        if files_left_out:
            # After the text: a retry of a failed send does not repeat the notice.
            waba.send_waba_error(crm, client, files_left_out, phone=phone)
        return send_result

    caption = text.strip() if text else ""
    send_result = None
    for file in files:
        uploaded_id = _upload_file(phone, file, crm.file_as_url)
        file_message = {key: value for key, value in message.items() if key not in ("type", "text")}
        file_message.update(_file_message(file, uploaded_id, caption, crm.file_as_url))
        send_result = waba.send_message_from_phone(phone, file_message)
        if handle_waba_send_error(task, send_result, crm, client, phone, message=file_message):
            return send_result
    return send_result


def send_sms(task, phone, crm, client, body, crm_user_id, sms_message_id):
    """Bitrix SMS provider message -> WhatsApp; optionally mirror it to the open line."""
    command = _extract_wa_command(body)
    if command:
        try:
            return dispatch_wa_command(command, phone, client)
        except Exception as e:
            return {"error": True, "message": _wa_command_exception_text(e)}

    if not phone:
        return "WABA phone not found"
    extra = {"biz_opaque_callback_data": {"bitrix_user_id": crm_user_id, "sms_message_id": sms_message_id}}
    try:
        message = build_message(phone, crm, client, body, extra)
    except TRANSIENT_ERRORS:
        raise
    except Exception as e:
        result = _report_message_error(crm, client, phone, e)
        if crm and sms_message_id:
            crm.update_sms_status(sms_message_id, "failed")
        return result
    send_result = waba.send_message_from_phone(phone, message)
    if not crm:
        return send_result
    if handle_waba_send_error(task, send_result, crm, client, phone):
        return send_result
    if phone.ChatFromSms:
        crm.send_message(client, body, sync=True, manager_id=0)
    return send_result


def find_ctwa(portal, ctwa_id=None, client_phone=None):
    # CTWA ID has priority; phone lookup is a fallback for robots that pass only a client phone.
    ctwa_id = str(ctwa_id or "").strip()
    if ctwa_id:
        ctwa = Ctwa.objects.filter(id=ctwa_id).first()
        if ctwa:
            return ctwa

    phones = _normalize_phone_value(client_phone)
    if not phones:
        return None

    ctwa_qs = Ctwa.objects.filter(phone__in=phones)
    if portal:
        ctwa_qs = ctwa_qs.filter(
            Q(waba_phone__knot__line__portal=portal)
            | Q(waba__phones__knot__line__portal=portal)
        )
    return ctwa_qs.distinct().first()
