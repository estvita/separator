import base64
import json
import logging
import re
import uuid
import os
import redis
import requests
from django.core.signing import TimestampSigner
from urllib.parse import quote, urlparse
from datetime import timedelta
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from django.contrib import messages
from django.conf import settings
from django.shortcuts import get_object_or_404

from celery import current_app, shared_task

import separator.waba.outbound as waba_outbound
import separator.waba.tasks as waba_tasks
from separator.knot.models import Knot
from separator.knot import channels as knot_channels
from separator.knot import crm as knot_crm

from .models import App, AppInstance, Bitrix, Line, VerificationCode, Credential
from .events import save_event
from .models import User as B24_user
from .retry import RETRY_KWARGS, TRANSIENT_ERRORS

import separator.bitrix.tasks as bitrix_tasks

if settings.ASTERX_SERVER:
    from separator.asterx.models import Server
    from separator.asterx.utils import send_call_info

redis_client = redis.StrictRedis.from_url(settings.REDIS_URL)


IMBOT_V2_EVENTS = frozenset({
    "ONIMBOTV2MESSAGEADD",
    "ONIMBOTV2MESSAGEUPDATE",
    "ONIMBOTV2MESSAGEDELETE",
    "ONIMBOTV2REACTIONCHANGE",
    "ONIMBOTV2COMMANDADD",
    "ONIMBOTV2JOINCHAT",
    "ONIMBOTV2CONTEXTGET",
    "ONIMBOTV2DELETE",
})


logger = logging.getLogger("django")

class BitrixAuthError(Exception):
    pass


def get_app(auth_id, member_id, require_installed=True):
    """Return our App and its app.info installation for a token issued on member_id's portal."""
    if not auth_id or not member_id:
        raise BitrixAuthError("Bitrix24 authorization data is missing")
    response = requests.get(
        f"{settings.BITRIX_OAUTH_URL}/rest/app.info", params={"auth": auth_id}, timeout=(5, 15),
    )
    response.raise_for_status()
    app_data = response.json().get("result")
    install = app_data.get("install") if isinstance(app_data, dict) else None
    if (
        not isinstance(install, dict)
        or install.get("member_id") != member_id
        or not install.get("domain")
        or (require_installed and install.get("installed") is not True)
    ):
        raise BitrixAuthError("Bitrix24 token does not belong to this portal installation")

    app = App.objects.get(client_id=app_data.get("client_id"))
    try:
        server_version = install.get("version")
        server_version = int(server_version) if server_version is not None else None
    except Exception:
        server_version = None

    try:
        if not app.autologin:
            app.autologin = False
        elif app.min_version == 0:
            app.autologin = True
        elif server_version is not None and server_version > app.min_version:
            app.autologin = False
    except Exception:
        pass

    return app, install


def send_error_to_openline(app_instance_id, user_phone, error_msg, connector_code, line_id):
    bitrix_tasks.send_messages.delay(
        app_instance_id,
        user_phone,
        f"[color=#ff0000]{error_msg}[/color]",
        connector_code,
        line_id,
        manager_id=0,
    )


def admin_portals(user):
    """Portals where the user is an active Bitrix24 administrator."""
    portal_ids = B24_user.objects.filter(
        owner=user,
        admin=True,
        active=True,
        bitrix__isnull=False,
    ).values_list("bitrix_id", flat=True)
    return Bitrix.objects.filter(id__in=portal_ids).distinct()


def get_instances(request, service=None):
    portals = admin_portals(request.user)
    lines = Line.objects.filter(portal__in=portals, connector__isnull=True).distinct()
    if service:
        instances = AppInstance.objects.filter(portal__in=portals, app__connectors__service=service).distinct()
        # A line is busy for the service when its connector of that service already serves a channel.
        busy = Line.objects.filter(
            portal=OuterRef("portal"), line_id=OuterRef("line_id"), connector__service=service, knot__isnull=False,
        )
        lines = lines.exclude(Exists(busy))
        return portals, instances, lines
    else:
        return portals, lines


def get_line_app_instance(line: Line, connector_service=None):
    if not line or not line.portal_id:
        return None

    instances = AppInstance.objects.filter(portal=line.portal).select_related("app", "portal")
    if connector_service:
        instances = instances.filter(app__connectors__service=connector_service)
    elif line.connector_id:
        instances = instances.filter(app__connectors=line.connector)
    else:
        instances = instances.filter(app__connectors__isnull=False)
    return instances.distinct().order_by("id").first()


def line_for(portal, line_id, connector, name=None):
    """Binding of the connector to the open line; the line's own record (connector=None) is created if missing."""
    line_id = str(line_id)
    line, _ = Line.objects.get_or_create(
        portal=portal, line_id=line_id, connector=None, defaults={"name": name or "openline"},
    )
    binding, _ = Line.objects.get_or_create(
        portal=portal, line_id=line_id, connector=connector, defaults={"name": line.name},
    )
    return binding


def sync_portal_open_lines(appinstance: AppInstance):
    if not appinstance or not appinstance.portal_id:
        return 0

    synced = 0
    limit = 50
    offset = 0

    try:
        while True:
            response = bitrix_tasks.call_api(appinstance.id, "imopenlines.config.list.get", {
                "PARAMS": {
                    "select": ["ID", "LINE_NAME"],
                    "order": {"ID": "ASC"},
                    "limit": limit,
                    "offset": offset,
                }
            })
            configs = response.get("result") if isinstance(response, dict) else response
            if not isinstance(configs, list) or not configs:
                break

            for config in configs:
                if not isinstance(config, dict):
                    continue
                bitrix_line_id = str(config.get("ID") or config.get("id") or "").strip()
                if not bitrix_line_id:
                    continue

                name = config.get("LINE_NAME") or config.get("line_name") or config.get("NAME") or "openline"
                Line.objects.get_or_create(
                    line_id=bitrix_line_id, portal=appinstance.portal, connector=None, defaults={"name": name},
                )
                Line.objects.filter(line_id=bitrix_line_id, portal=appinstance.portal).exclude(name=name).update(
                    name=name,
                )
                synced += 1

            if len(configs) < limit:
                break
            offset += limit
    except Exception:
        logger.warning("Failed to sync open lines for AppInstance %s", appinstance.id, exc_info=True)

    return synced


def get_b24_user(app: App, portal: Bitrix, auth_id, refresh_id=None):
    """Save the portal user the token belongs to. Network failures stay requests exceptions: Celery retries them."""
    response = requests.post(f"{portal.protocol}://{portal.domain}/rest/profile", json={"auth": auth_id}, timeout=10)
    try:
        body = response.json()
    except ValueError as e:
        raise requests.RequestException(f"profile: {response.status_code}, the answer is not JSON") from e
    profile = body.get("result") if isinstance(body, dict) else None
    if not isinstance(profile, dict) or not profile.get("ID"):
        error = body if isinstance(body, dict) else {}
        raise BitrixAuthError(
            f"profile: {response.status_code} {error.get('error', '')} {error.get('error_description', '')}".rstrip()
        )
    admin = profile.get("ADMIN")
    user_id = profile["ID"]

    b24_user, user_created = B24_user.objects.get_or_create(
        bitrix=portal,
        user_id=user_id,
        defaults={
            "admin": admin
        }
    )

    if not user_created:
        b24_user.admin = admin
        b24_user.active = True
        b24_user.save(update_fields=["admin", "active"])

    app_instance = AppInstance.objects.filter(portal=portal, app=app).first()
    if app_instance:
        cred, created = Credential.objects.get_or_create(
            app_instance=app_instance,
            user=b24_user,
            defaults={
                "access_token": auth_id,
                "refresh_token": refresh_id or " ",
            }
        )
        if not created:
            cred.access_token = auth_id
            update_fields = ["access_token", "refresh_date"]
            if refresh_id is not None:
                cred.refresh_token = refresh_id
                update_fields.append("refresh_token")
            cred.refresh_date = timezone.now()
            cred.save(update_fields=["access_token", "refresh_token", "refresh_date"])
    return b24_user


def deactivate_old_line(request, old_line, connector, connector_service, app_instance):
    """Switch the connector off on the line the channel leaves; a failure must not block the new line."""
    try:
        old_app_instance = get_line_app_instance(old_line, connector_service) or app_instance
        old_code = old_line.connector.code if old_line.connector_id else connector.code
        bitrix_tasks.call_api(old_app_instance.id, "imconnector.activate", {
            "CONNECTOR": old_code,
            "LINE": old_line.line_id,
            "ACTIVE": 0,
        })
    except Exception as exc:
        if request is not None:
            portal = old_line.portal.domain if old_line.portal_id else ""
            messages.warning(request, f"Не удалось отключить старую линию {old_line.line_id} {portal}: {exc}")


def connect_line(request, line_id, entity, connector_service, portals=None):
    """portals: CRM accounts the user may link to (their lines and installations only); None: no limit."""
    if not line_id:
        messages.warning(request, "Необходимо выбрать линию из списка или создать новую.")
        return
    line_id = str(line_id)
    if line_id.startswith("create__"):
        instance_id = line_id.split("__")[1]
        app_instances = AppInstance.objects.all() if portals is None else AppInstance.objects.filter(portal__in=portals)
        app_instance = get_object_or_404(app_instances, id=instance_id)
        connector = app_instance.app.connectors.filter(service=connector_service).first()
        if not connector:
            messages.error(request, "Не найден коннектор для установки приложения.")
            return
        if entity.knot.line:
            deactivate_old_line(request, entity.knot.line, connector, connector_service, app_instance)
        line_name = entity.knot.label

        params = {}

        if connector.default_line_params and isinstance(connector.default_line_params, dict):
            params.update(connector.default_line_params)

        params["LINE_NAME"] = line_name
        params["ACTIVE"] = "Y"

        create_payload = {
            "PARAMS": params
        }
        result = bitrix_tasks.call_api(app_instance.id, "imopenlines.config.add", create_payload)
        if result and result.get("result"):
            new_line_id = result["result"]
            line = line_for(app_instance.portal, new_line_id, connector, name=line_name)
            entity.knot.attach_line(line)

            activate_payload = {
                "CONNECTOR": connector.code,
                "LINE": new_line_id,
                "ACTIVE": 1,
            }
            bitrix_tasks.call_api(app_instance.id, "imconnector.activate", activate_payload)
            if connector.service != "telegram":
                bitrix_tasks.messageservice_add.delay(app_instance.id, entity.knot.id)
            messages.success(request, f"Создана и подключена линия {new_line_id}")
        else:
            messages.error(request, f"Ошибка при создании линии: {result}")
            return
    else:
        lines = Line.objects.all() if portals is None else Line.objects.filter(portal__in=portals)
        open_line = get_object_or_404(lines, id=line_id)
        app_instance = get_line_app_instance(open_line, connector_service)
        if not app_instance:
            messages.error(request, "Не найдена установка приложения для портала линии.")
            return
        connector = app_instance.app.connectors.filter(service=connector_service).first()
        if not connector:
            messages.error(request, "Не найден коннектор для установки приложения.")
            return
        line = line_for(open_line.portal, open_line.line_id, connector)
        if connector.service != "telegram":
            bitrix_tasks.messageservice_add.delay(app_instance.id, entity.knot.id)
        if entity.knot.line:
            if entity.knot.line_id == line.id:
                messages.warning(request, "Эта линия уже используется.")
                return
            deactivate_old_line(request, entity.knot.line, connector, connector_service, app_instance)
        response = bitrix_tasks.call_api(app_instance.id, "imconnector.activate", {
            "CONNECTOR": connector.code,
            "LINE": line.line_id,
            "ACTIVE": 1,
        })
        if response.get("result"):
            entity.knot.attach_line(line)
            messages.success(request, "Линия подключена")


# Подписка на события
def events_bind(appinstance: AppInstance):
    handler_url = appinstance.app.get_bitrix_handler_url() if appinstance.app else ""
    if not handler_url:
        return
    try:
        existing = bitrix_tasks.call_api(appinstance.id, "event.get", {})
    except Exception:
        existing = {}

    if isinstance(existing, str):  # call_method() found no administrator's access
        raise BitrixAuthError(f"event.get: {existing}")

    handlers = existing.get("result")
    if handlers is None:
        handlers = existing if isinstance(existing, list) else []

    for event in appinstance.app.events.strip().splitlines():
        event = event.strip()
        if not event:
            continue

        matched_handlers = [h for h in handlers if h.get("event") == event]
        has_current = any(h.get("handler") == handler_url for h in matched_handlers)
        for h in matched_handlers:
            if h.get("handler") and h.get("handler") != handler_url:
                bitrix_tasks.call_api.delay(
                    appinstance.id,
                    "event.unbind",
                    {"event": event, "HANDLER": h.get("handler")},
                )

        if not has_current:
            payload = {
                "event": event,
                "HANDLER": handler_url,
            }
            bitrix_tasks.call_api.delay(appinstance.id, "event.bind", payload)


def register_connector(appinstance: AppInstance, connector):
    url = appinstance.app.site

    if not connector.icon:
        return None

    try:
        with open(connector.icon.path, "rb") as file:
            image_data = file.read()
            encoded_image = base64.b64encode(image_data).decode("utf-8")
            connector_logo = f"data:image/svg+xml;base64,{encoded_image}"

        payload = {
            "ID": connector.code,
            "NAME": connector.name,
            "ICON": {
                "DATA_IMAGE": connector_logo,
            },
            "PLACEMENT_HANDLER": f"https://{url}/placement/?inst={appinstance.id}",
        }

        bitrix_tasks.call_api.delay(appinstance.id, "imconnector.register", payload)

    except FileNotFoundError:
        return None
    except Exception:
        return None


def queue_app_features(appinstance: AppInstance):
    app = appinstance.app
    if not app:
        return

    for feature in app.features.filter(active=True):
        placement_codes = [p.strip() for p in (feature.placements or "").splitlines() if p.strip()]
        if placement_codes:
            for placement_code in placement_codes:
                bitrix_tasks.register_feature.delay(appinstance.id, feature.id, placement_code=placement_code)
            continue
        bitrix_tasks.register_feature.delay(appinstance.id, feature.id)


def extract_files(data):
    files = []
    i = 0
    while True:
        # Формируем ключи для доступа к данным файлов
        name_key = f"data[MESSAGES][0][message][files][{i}][name]"
        link_key = f"data[MESSAGES][0][message][files][{i}][link]"
        download_link_key = f"data[MESSAGES][0][message][files][{i}][downloadLink]"
        type_key = f"data[MESSAGES][0][message][files][{i}][type]"
        mime_key = f"data[MESSAGES][0][message][files][{i}][mime]"
        size_key = f"data[MESSAGES][0][message][files][{i}][size]"
        sizef_key = f"data[MESSAGES][0][message][files][{i}][sizef]"

        # Проверяем, существуют ли такие ключи в словаре
        if name_key in data and (download_link_key in data or link_key in data):
            # Добавляем название и ссылку в список
            files.append(
                {
                    "name": data.get(name_key),
                    "link": data.get(download_link_key) or data.get(link_key),
                    "download_link": data.get(download_link_key),
                    "source_link": data.get(link_key),
                    "type": data.get(type_key),
                    "mime": data.get(mime_key),
                    "size": data.get(size_key),
                    "sizef": data.get(sizef_key),
                },
            )
            i += 1
        else:
            break

    return files


def upload_file(appinstance, storage_id, fileContent, filename):
    payload = {
        "id": storage_id,
        "fileContent": fileContent,
         "data": {"NAME": filename},
         "generateUniqueName": True,
    }
    upload_to_bitrix = bitrix_tasks.call_api(appinstance.id, "disk.storage.uploadfile", payload)
    if "result" in upload_to_bitrix:
        return upload_to_bitrix["result"]
    else:
        return None


def send_delivery_status(appinstance_id, connector_code, line_id, chat_id, message_id):
    status_data = {
        "CONNECTOR": connector_code,
        "LINE": line_id,
        "MESSAGES": [
            {
                "im": {
                    "chat_id": chat_id,
                    "message_id": message_id,
                },
            },
        ],
    }
    bitrix_tasks.call_api.delay(appinstance_id, "imconnector.send.status.delivery", status_data)


@shared_task(queue='bitrix', **RETRY_KWARGS)
def bizproc_processor(data):
    try:
        access_token = data.get("auth[access_token]")
        if not access_token:
            raise ValueError("Missing auth[access_token]")
        application_token = data.get("auth[application_token]")
        try:
            app, _install = get_app(access_token, data.get("auth[member_id]"))
        except requests.RequestException:
            raise
        except Exception as e:
            raise Exception(f"App not found: {e}")
        try:
            appinstance = AppInstance.objects.filter(application_token=application_token).first()
        except TRANSIENT_ERRORS:
            raise
        except Exception as e:
            raise Exception(f"AppInstance not found for token {application_token}: {e}")

        if not appinstance:
            raise Exception(f"AppInstance not found for token {application_token}")
        
        if appinstance and appinstance.app and appinstance.app.save_events:
            save_event(appinstance.app, appinstance.portal, data)
        
        code = str(data.get("code") or "").strip()
        if not code:
            raise Exception("Missing bizproc code")

        grant = appinstance.get_feature_grant(code)
        if grant:
            if grant.feature and not grant.feature.active:
                return f"Feature {code} is inactive"
            if grant.date_end and grant.date_end <= timezone.now():
                return f"Feature {code} subscription expired"

        if code == "separator_auto_finish_chat":
            return bitrix_tasks.auto_finish_chat(appinstance.id, data)

        if code == "separator_ctwa_tracker":
            ctwa_id = data.get("properties[ctwa_id]")
            client_phone = data.get("properties[client_phone]")
            ctwa = waba_outbound.find_ctwa(appinstance.portal, ctwa_id=ctwa_id, client_phone=client_phone)
            if not ctwa:
                return "ctwa not found"

            custom_data = {}

            amount_raw = data.get("properties[amount]")
            if amount_raw:
                try:
                    custom_data["value"] = float(amount_raw)
                except ValueError:
                    pass

            currency_raw = data.get("properties[currency]")
            if currency_raw:
                custom_data["currency"] = str(currency_raw).strip()

            event_name_raw = data.get("properties[event_name]")
            event_name = str(event_name_raw).strip() if event_name_raw else ""
            if event_name:
                waba_tasks.send_ctwa_conversion.delay(
                    str(ctwa.id),
                    event=event_name,
                    custom_data=custom_data,
                )
            return

        raise Exception(f"Unhandled bizproc code {code}")
    except TRANSIENT_ERRORS:
        raise


@shared_task(bind=True, queue='bitrix_sms', **RETRY_KWARGS)
def sms_processor(self, data, service):
    application_token = data.get("auth[application_token]")
    manager_id = data.get("auth[user_id]")
    message_id = data.get("message_id")

    app_instance = AppInstance.objects.filter(application_token=application_token).first()
    if not app_instance:
        raise Exception("app not found")
    if app_instance.app and app_instance.app.save_events:
        save_event(app_instance.app, app_instance.portal, data)

    sender = data.get("code", "").split('_')[-1]
    message_to = data.get("message_to")
    knot = None
    if service == "waba":
        knot = Knot.objects.filter(
            waba_phone__phone=f"+{sender}",
            line__portal=app_instance.portal,
            line__connector__service="waba",
        ).select_related("waba_phone", "waba_phone__waba", "line", "line__connector").first()
    elif service == "waweb":
        knot = Knot.objects.filter(waweb_session__phone=sender).select_related("line", "line__connector").first()
    if not knot:
        return f"{service} channel not found"

    send_result = knot_channels.send_sms(
        self, knot, knot_crm.target(knot), message_to, data.get("message_body"), manager_id, message_id,
    )
    if service != "waba" and "error" in (send_result if isinstance(send_result, dict) else {}):
        raise requests.RequestException(send_result)
    return send_result


@shared_task(bind=True, queue='bitrix', **RETRY_KWARGS)
def event_processor(self, data):
    try:
        event = data.get("event").upper()
        user_id = data.get("auth[user_id]")
        auth_status = data.get("auth[status]")
        scope = data.get("auth[scope]")
        access_token = data.get("auth[access_token]")
        refresh_token = data.get("auth[refresh_token]")
        application_token = data.get("auth[application_token]")
        member_id = data.get("auth[member_id]")
        scope = scope or ""
        appinstance = None

        if event == "ONAPPINSTALL":
            try:
                app, install = get_app(access_token, member_id)
            except Exception as e:
                raise Exception(f"App not found for token {application_token}: {e}")
            domain = install["domain"]
            # The installation page has already saved the protocol; the event names it for a portal without that page.
            scheme = urlparse(data.get("auth[client_endpoint]") or "").scheme
            portal, _ = Bitrix.objects.get_or_create(
                member_id=member_id,
                defaults={
                    "domain": domain,
                    "protocol": "http" if scheme == "http" else "https",
                }
            )

            if portal.domain != domain:
                portal.domain = domain
                portal.save(update_fields=["domain"])

            appinstance, _ = AppInstance.objects.update_or_create(
                application_token=application_token,
                defaults={
                    "app": app,
                    "portal": portal,
                    "auth_status": auth_status,
                    "owner": portal.owner,
                    "portal_app_id": None,
                }
            )

            get_b24_user(app, portal, access_token, refresh_token)

            if "disk" in scope:
                storage_data = bitrix_tasks.call_api(appinstance.id, "disk.storage.getforapp", {})
                if "result" in storage_data:
                    storage_id = storage_data["result"]["ID"]
                    appinstance.storage_id = storage_id
                    appinstance.save(update_fields=["storage_id"])

            def register_events_and_connectors():
                errors = []
                try:
                    sync_portal_open_lines(appinstance)
                except Exception as e:
                    errors.append(f"sync_portal_open_lines: {e}")

                try:
                    events_bind(appinstance)
                except Exception as e:
                    errors.append(f"events_bind: {e}")

                try:
                    queue_app_features(appinstance)
                except Exception as e:
                    errors.append(f"queue_app_features: {e}")
                
                if app.connectors.exists():
                    for connector in app.connectors.all():
                        try:
                            register_connector(appinstance, connector)
                        except Exception as e:
                            errors.append(f"register_connector {connector.id}: {e}")

                if errors:
                    raise Exception("; ".join(errors))

            transaction.on_commit(register_events_and_connectors)

            if settings.ASTERX_SERVER and app.asterx:
                from separator.asterx.views import get_portal_settings
                get_portal_settings(member_id)

            if portal.owner:
                return "App successfully created/updated and linked"

            verify_code = VerificationCode.objects.filter(portal=portal).first()

            if verify_code:
                code = verify_code.code
            else:
                code = uuid.uuid4()
                VerificationCode.objects.create(
                    portal=portal,
                    code=code,
                    expires_at=timezone.now() + timedelta(days=1),
                )

            payload = {
                "message": f"Для привязки портала перейдите по ссылке https://{appinstance.app.site}/portals/?code={code}",
                "USER_ID": user_id,
            }
            bitrix_tasks.call_api.delay(appinstance.id, "im.notify.system.add", payload)
        else:
            appinstance = AppInstance.objects.get(application_token=application_token)

        if appinstance and appinstance.app and appinstance.app.save_events:
            save_event(appinstance.app, appinstance.portal, data)

        if event in IMBOT_V2_EVENTS:
            current_app.send_task(
                "imbot.process_event",
                args=[dict(data.items())],
                queue="imbot",
            )
            return
        
        if event == "ONIMCONNECTORMESSAGEADD":
            connector_code = data.get("data[CONNECTOR]")
            line_id = data.get("data[LINE]")
            message_id = data.get("data[MESSAGES][0][im][message_id]")
            chat_id = data.get("data[MESSAGES][0][im][chat_id]")
            chat = data.get("data[MESSAGES][0][chat][id]")
            raw_text = data.get("data[MESSAGES][0][message][text]", "")
            text = raw_text
            if text:
                text = text.replace("[br]", "\n")
                text = re.sub(r"\[/?[a-zA-Z*][a-zA-Z0-9*]*\]|\[[a-zA-Z0-9\s]+=[^\]]+\]", "", text)

            # Если после имени оператора нет [br] (например, идёт перевод строки),
            # префикс не удалится и template+/interactive+ уйдёт обычным текстом.
            shortcode_text = text
            if re.match(r"^\[b\][^\[\]\r\n]+:\[/b\][ \t]*\[br\]", raw_text):
                body = text.partition("\n")[2].lstrip()
                if body.startswith(("template+", "interactive+")):
                    shortcode_text = body

            files = extract_files(data) if data.get("data[MESSAGES][0][message][files][0][type]") else []
            knot = (
                Knot.objects.select_related("line", "line__connector")
                .filter(line__line_id=line_id, line__portal=appinstance.portal, line__connector__code=connector_code)
                .first()
            )
            crm = knot_crm.target(knot)
            if not crm:
                send_error_to_openline(appinstance.id, chat, "Channel not found for Bitrix line", connector_code, line_id)
                return "Channel not found for Bitrix line"

            send_result = knot_channels.send_from_crm(self, knot, crm, {
                "client": chat,
                "chat_id": chat_id,
                "text": text,
                "raw_text": raw_text,
                "shortcode_text": shortcode_text,
                "files": files,
                "crm_user_id": user_id,
            })
            if "error" not in (send_result if isinstance(send_result, dict) else {}):
                send_delivery_status(appinstance.id, connector_code, line_id, chat_id, message_id)
            return send_result

        elif event == "ONIMCONNECTORSTATUSDELETE":
            Knot.objects.filter(
                line__portal=appinstance.portal,
                line__line_id=data.get("data[line]"),
                line__connector__code=data.get("data[connector]"),
            ).update(line=None)

        elif event == "ONIMCONNECTORLINEDELETE":
            Line.objects.filter(line_id=data.get("data"), portal=appinstance.portal).delete()
            
        # AsterX
        elif event == "ONEXTERNALCALLSTART":
            try:
                pbxs = Server.objects.filter(settings__app_instance=appinstance)
                b24_user_id = data.get('data[USER_ID]')
                phone_number = data.get('data[PHONE_NUMBER_INTERNATIONAL]')
                call_id = data.get('data[CALL_ID]')
                payload = {
                    'event': event,
                    'b24_user_id': b24_user_id,
                    'phone_number': phone_number,
                    'call_id': call_id,
                }
                for pbx in pbxs:
                    send_call_info(pbx.id, payload)
            except Exception:
                raise
        
        elif event == "ONEXTERNALCALLBACKSTART":
            try:
                pbx = Server.objects.filter(settings__app_instance=appinstance).first()
                phone_number = data.get('data[PHONE_NUMBER]')
                payload = {
                    'event': event,
                    'phone_number': phone_number,
                }
                send_call_info(pbx.id, payload)
            except Exception:
                raise

        elif event == "ONAPPUNINSTALL":
            appinstance.delete()

    except TRANSIENT_ERRORS:
        raise
    except Exception:
        raise


def save_temp_file(file_content, filename, app_instance):
    """
    Saves file content locally and returns a signed URL for Bitrix to download.
    file_content: bytes
    host: optional, override domain for file url
    """
    try:
        # Separate folder per file: original names from channels may repeat.
        filename = os.path.basename(str(filename or "")) or "file"
        relative_path = f"{uuid.uuid4().hex}/{filename}"
        file_path = os.path.join(settings.MEDIA_ROOT, 'temp', relative_path)
        os.makedirs(os.path.dirname(file_path), exist_ok=True)

        with open(file_path, 'wb') as f:
            f.write(file_content)

        signer = TimestampSigner()
        # Original names may contain spaces and non-ASCII characters: the URL must stay valid.
        signed_path = quote(signer.sign(relative_path), safe="/:")
        base_url = getattr(settings, "BITRIX_TEMP_FILE_BASE_URL", "").strip().rstrip("/")
        if base_url:
            file_url = f"{base_url}{settings.MEDIA_URL}temp/?{signed_path}"
        else:
            # Accept host override via app_instance.host if present, else use app_instance.app.site.domain
            domain = getattr(app_instance, 'host', None)
            if not domain:
                domain = app_instance.app.site.domain
            # Ensure domain doesn't have protocol
            domain = domain.replace("http://", "").replace("https://", "").strip("/")
            file_url = f"https://{domain}{settings.MEDIA_URL}temp/?{signed_path}"

        # Schedule deletion after configured TTL
        ttl = getattr(settings, 'BITRIX_TEMP_FILE_TTL', 1800)
        try:
            bitrix_tasks.delete_temp_file.apply_async(args=[file_path], countdown=ttl)
        except Exception:
            pass

        return file_url

    except Exception as e:
        logger.error(f"Error handling temp file: {e}")
        return None
