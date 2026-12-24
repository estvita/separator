import logging
import re
from datetime import datetime, timezone as dt_timezone

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.conf import settings
import requests
from celery import shared_task

from separator.knot import crm as knot_crm

from .models import (
    OlxAdvert,
    OlxCategory,
    OlxCategoryAttribute,
    OlxCity,
    OlxDistrict,
    OlxRegion,
    OlxThread,
    OlxUser,
)
from .utils import deactivate_task

logger = logging.getLogger("django")
EPOCH = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)


def _partner_request(user, method, path, **kwargs):
    base_url = f"https://www.{user.olxapp.client_domain}/api/partner"
    headers = {
        "Authorization": f"Bearer {user.access_token}",
        "Version": "2.0",
    }
    response = requests.request(method, f"{base_url}{path}", headers=headers, **kwargs)
    if response.status_code == 401:
        refresh_token(user.olx_id)
        user.refresh_from_db(fields=["access_token"])
        headers["Authorization"] = f"Bearer {user.access_token}"
        response = requests.request(method, f"{base_url}{path}", headers=headers, **kwargs)
    return response


def _items(response):
    payload = response.json()
    if isinstance(payload, dict):
        return payload.get("data", [])
    return payload


def _working_user(client_domain):
    return (
        OlxUser.objects.select_related("olxapp")
        .filter(olxapp__client_domain=client_domain, access_token__isnull=False)
        .exclude(access_token="")
        .order_by("attempts", "id")
        .first()
    )


def _sync_regions_for_user(user, client_domain):
    regions_response = _partner_request(user, "GET", "/regions")
    regions_by_olx_id = {}
    if regions_response.status_code == 200:
        for item in _items(regions_response):
            region, _ = OlxRegion.objects.update_or_create(
                client_domain=client_domain,
                olx_id=item["id"],
                defaults={"name": item.get("name") or ""},
            )
            regions_by_olx_id[region.olx_id] = region
    return regions_by_olx_id


def _sync_cities_for_user(user, client_domain):
    regions_by_olx_id = _sync_regions_for_user(user, client_domain)
    offset = 0
    limit = 1000
    synced = 0
    while True:
        cities_response = _partner_request(user, "GET", "/cities", params={"offset": offset, "limit": limit})
        if cities_response.status_code != 200:
            raise Exception(f"OLX cities sync failed: {cities_response.status_code} {cities_response.text}")
        cities = _items(cities_response)
        for item in cities:
            OlxCity.objects.update_or_create(
                client_domain=client_domain,
                olx_id=item["id"],
                defaults={
                    "region": regions_by_olx_id.get(item.get("region_id")),
                    "name": item.get("name") or "",
                    "county": item.get("county") or "",
                    "municipality": item.get("municipality") or "",
                    "latitude": item.get("latitude"),
                    "longitude": item.get("longitude"),
                },
            )
            synced += 1
        if len(cities) < limit:
            break
        offset += limit
    return synced


def _sync_districts_for_user(user, client_domain):
    cities_by_olx_id = {
        city.olx_id: city
        for city in OlxCity.objects.filter(client_domain=client_domain)
    }
    districts_response = _partner_request(user, "GET", "/districts")
    if districts_response.status_code != 200:
        raise Exception(f"OLX districts sync failed: {districts_response.status_code} {districts_response.text}")
    synced = 0
    for item in _items(districts_response):
        city = cities_by_olx_id.get(item.get("city_id"))
        if not city:
            continue
        OlxDistrict.objects.update_or_create(
            client_domain=client_domain,
            olx_id=item["id"],
            defaults={
                "city": city,
                "name": item.get("name") or "",
                "latitude": item.get("latitude"),
                "longitude": item.get("longitude"),
            },
        )
        synced += 1
    return synced


@shared_task(queue='olx')
def sync_olx_geo(section, client_domains=None):
    result = {}
    client_domains = client_domains or list(
        OlxUser.objects.filter(olxapp__isnull=False)
        .values_list("olxapp__client_domain", flat=True)
        .distinct()
    )
    for client_domain in client_domains:
        user = _working_user(client_domain)
        if not user:
            result[client_domain] = "no working token"
            continue
        if section == "cities":
            result[client_domain] = _sync_cities_for_user(user, client_domain)
        elif section == "districts":
            result[client_domain] = _sync_districts_for_user(user, client_domain)
    return result

@shared_task(queue='olx')
def refresh_token(olx_user_id):
    user = OlxUser.objects.get(olx_id=olx_user_id)
    olx_app = user.olxapp
    api_url = f"https://www.{olx_app.client_domain}/api/open/oauth/token"

    payload = {
        "grant_type": "refresh_token",
        "client_id": olx_app.client_id,
        "client_secret": olx_app.client_secret,
        "refresh_token": user.refresh_token,
    }

    get_token = requests.post(api_url, json=payload)
    if user.status != get_token.status_code:
        user.status = get_token.status_code

    if get_token.status_code == 200:
        user.attempts = 0
        token_data = get_token.json()
        user.access_token = token_data.get("access_token")
        user.refresh_token = token_data.get("refresh_token")
        user.save()
    else:
        user.attempts += 1
        user.save()
        deactivate_task(user.olx_id)
        try:
            error = get_token.json()
            error_text = error.get("error_human_title") or error.get("error_description") or get_token.text
        except ValueError:
            error_text = get_token.text
        raise Exception(
            f"OLX refresh token failed for user {olx_user_id}: "
            f"{get_token.status_code} {error_text}"
        )
    return get_token.status_code


@shared_task(queue='olx')
def refresh_tokens():
    accounts = OlxUser.objects.all()
    for account in accounts:
        if account.attempts > settings.OLX_CHECK_ATTEMTS:
            continue
        refresh_token.delay(account.olx_id)


@shared_task(queue='olx')
def process_olx_pushups():
    now = timezone.now()
    adverts = OlxAdvert.objects.select_related("olx_user__olxapp").filter(
        pushup_enabled=True,
        pushup_interval_days__gt=0,
        next_pushup_at__lte=now,
    )
    for advert in adverts:
        user = advert.olx_user
        if user.knot.date_end and now > user.knot.date_end:
            continue

        response = _partner_request(
            user,
            "POST",
            f"/adverts/{advert.advert_id}/paid-features",
            json={
                "code": "pushup",
                "payment_method": advert.pushup_payment_method or "account",
            },
        )
        if response.status_code == 204:
            advert.last_pushup_at = now
            advert.next_pushup_at = advert.calculate_next_pushup_at(now)
            advert.last_pushup_error = ""
            advert.save(update_fields=["last_pushup_at", "next_pushup_at", "last_pushup_error"])
        else:
            advert.last_pushup_error = f"{response.status_code} {response.text}"[:2000]
            advert.next_pushup_at = advert.calculate_next_pushup_at(now)
            advert.save(update_fields=["last_pushup_error", "next_pushup_at"])


@shared_task(queue='olx')
def sync_olx_dictionaries(olx_user_id):
    user = OlxUser.objects.select_related("olxapp").get(olx_id=olx_user_id)
    client_domain = user.olxapp.client_domain

    regions_response = _partner_request(user, "GET", "/regions")
    regions_by_olx_id = {}
    if regions_response.status_code == 200:
        for item in _items(regions_response):
            region, _ = OlxRegion.objects.update_or_create(
                client_domain=client_domain,
                olx_id=item["id"],
                defaults={"name": item.get("name") or ""},
            )
            regions_by_olx_id[region.olx_id] = region

    offset = 0
    limit = 1000
    while True:
        cities_response = _partner_request(user, "GET", "/cities", params={"offset": offset, "limit": limit})
        if cities_response.status_code != 200:
            raise Exception(f"OLX cities sync failed: {cities_response.status_code} {cities_response.text}")
        cities = _items(cities_response)
        for item in cities:
            OlxCity.objects.update_or_create(
                client_domain=client_domain,
                olx_id=item["id"],
                defaults={
                    "region": regions_by_olx_id.get(item.get("region_id")),
                    "name": item.get("name") or "",
                    "county": item.get("county") or "",
                    "municipality": item.get("municipality") or "",
                    "latitude": item.get("latitude"),
                    "longitude": item.get("longitude"),
                },
            )
        if len(cities) < limit:
            break
        offset += limit

    cities_by_olx_id = {
        city.olx_id: city
        for city in OlxCity.objects.filter(client_domain=client_domain)
    }
    districts_response = _partner_request(user, "GET", "/districts")
    if districts_response.status_code == 200:
        for item in _items(districts_response):
            city = cities_by_olx_id.get(item.get("city_id"))
            if not city:
                continue
            OlxDistrict.objects.update_or_create(
                client_domain=client_domain,
                olx_id=item["id"],
                defaults={
                    "city": city,
                    "name": item.get("name") or "",
                    "latitude": item.get("latitude"),
                    "longitude": item.get("longitude"),
                },
            )

    synced_category_ids = set()

    def sync_categories(parent=None):
        params = {}
        if parent:
            params["parent_id"] = parent.olx_id
        response = _partner_request(user, "GET", "/categories", params=params)
        if response.status_code != 200:
            raise Exception(f"OLX categories sync failed: {response.status_code} {response.text}")
        for item in _items(response):
            category, _ = OlxCategory.objects.update_or_create(
                client_domain=client_domain,
                olx_id=item["id"],
                defaults={
                    "parent": parent,
                    "name": item.get("name") or "",
                    "photos_limit": item.get("photos_limit") or 0,
                    "is_leaf": bool(item.get("is_leaf")),
                },
            )
            if category.id in synced_category_ids:
                continue
            synced_category_ids.add(category.id)
            if category.is_leaf:
                sync_category_attributes(category)
            else:
                sync_categories(category)

    def sync_category_attributes(category):
        response = _partner_request(user, "GET", f"/categories/{category.olx_id}/attributes")
        if response.status_code != 200:
            return
        for item in _items(response):
            OlxCategoryAttribute.objects.update_or_create(
                category=category,
                code=item["code"],
                defaults={
                    "label": item.get("label") or item["code"],
                    "unit": item.get("unit"),
                    "validation": item.get("validation") or {},
                    "values": item.get("values") or [],
                },
            )

    sync_categories()
    return {
        "regions": OlxRegion.objects.filter(client_domain=client_domain).count(),
        "cities": OlxCity.objects.filter(client_domain=client_domain).count(),
        "districts": OlxDistrict.objects.filter(client_domain=client_domain).count(),
        "categories": OlxCategory.objects.filter(client_domain=client_domain).count(),
    }


THREADS_PAGE_SIZE = 50
LEGACY_CHAT_ID = re.compile(r"(\d+)-(.+)-(\d+)")


def _olx_headers(user):
    return {"Authorization": f"Bearer {user.access_token}", "Version": "2.0"}


def _parse_time(value):
    moment = parse_datetime(value) if value else None
    if moment and timezone.is_naive(moment):
        moment = timezone.make_aware(moment, dt_timezone.utc)
    return moment


def _message_order(message):
    return (_parse_time(message.get("created_at")) or EPOCH, int(message.get("id") or 0), message.get("uuid") or "")


def thread_for_chat(chat_id):
    """OLX thread behind a CRM chat ID."""
    thread = OlxThread.objects.select_related("olx_user__olxapp").filter(crm_chat_id=chat_id).first()
    if thread:
        return thread
    # Chats opened before crm_chat_id existed and not polled since: "<thread id>-<account>-<interlocutor id>".
    match = LEGACY_CHAT_ID.fullmatch(chat_id or "")
    if not match:
        raise OlxThread.DoesNotExist(f"OLX thread not found for chat {chat_id}")
    thread = OlxThread.objects.select_related("olx_user__olxapp").get(
        thread_id=int(match[1]), olx_user__olx_id=match[2], crm_chat_id__isnull=True,
    )
    thread.crm_chat_id = chat_id
    thread.interlocutor_id = thread.interlocutor_id or int(match[3])
    thread.save(update_fields=["crm_chat_id", "interlocutor_id"])
    return thread


def _remember_last_message(thread, message):
    thread.last_message_uuid = message.get("uuid") or ""
    thread.last_message_at = _parse_time(message.get("created_at")) or thread.last_message_at
    thread.last_message_id = int(message.get("id") or 0) or thread.last_message_id


def _new_messages(thread, messages):
    if thread.last_message_uuid:
        uuids = [message.get("uuid") for message in messages]
        if thread.last_message_uuid in uuids:
            return messages[uuids.index(thread.last_message_uuid) + 1:]
    if thread.last_message_at:
        return [m for m in messages if _message_order(m)[0] > thread.last_message_at]
    if thread.last_message_id:
        return [m for m in messages if int(m.get("id") or 0) > thread.last_message_id]
    return messages


def _sync_thread(user, data):
    """Find or create the local thread for an OLX thread object; returns (thread, created)."""
    thread_uuid = data.get("uuid")
    legacy_id = data.get("id")
    thread = None
    if thread_uuid:
        thread = OlxThread.objects.filter(olx_user=user, thread_uuid=thread_uuid).first()
    if thread is None and legacy_id:
        thread = OlxThread.objects.filter(olx_user=user, thread_id=legacy_id).first()
    created = thread is None
    if created:
        thread = OlxThread.objects.create(olx_user=user, thread_uuid=thread_uuid, thread_id=legacy_id)
    thread.thread_uuid = thread_uuid or thread.thread_uuid
    thread.thread_id = legacy_id or thread.thread_id
    thread.interlocutor_id = data.get("interlocutor_id") or thread.interlocutor_id
    if not thread.crm_chat_id:
        if created:
            thread.crm_chat_id = f"olx-{thread.pk}"
        else:
            # Keep the chat that already exists in the CRM for this thread.
            thread.crm_chat_id = f"{thread.thread_id}-{user.olx_id}-{thread.interlocutor_id}"
    thread.save()
    return thread, created


def _list_threads(base_url, headers):
    threads = []
    offset = 0
    while True:
        response = requests.get(f"{base_url}/api/partner/threads", headers=headers,
                                params={"offset": offset, "limit": THREADS_PAGE_SIZE})
        if response.status_code != 200:
            return response, threads
        page = response.json().get("data", [])
        threads.extend(page)
        if len(page) < THREADS_PAGE_SIZE:
            return response, threads
        offset += THREADS_PAGE_SIZE


def _crm_files(crm, message, headers):
    """Message attachments and CVs re-hosted for the CRM: OLX URLs need the partner token."""
    files = []
    for item in [*(message.get("attachments") or []), *(message.get("cvs") or [])]:
        url = item.get("url")
        if not url:
            continue
        name = item.get("name") or url.rstrip("/").rsplit("/", 1)[-1]
        response = requests.get(url, headers=headers, timeout=(10, 60))
        if response.status_code != 200:
            logger.warning("OLX attachment %s not downloaded: %s", url, response.status_code)
            continue
        file_url = crm.file_url(response.content, name)
        if file_url:
            files.append({"url": file_url, "name": name})
    return files


def crm_user_id(chat_id):
    thread = OlxThread.objects.filter(crm_chat_id=chat_id).only("interlocutor_id").first()
    return thread.interlocutor_id if thread else None


@shared_task(queue='olx')
def send_message(chat_id, text, files=None):
    thread = thread_for_chat(chat_id)
    user = thread.olx_user
    api_url = f"https://www.{user.olxapp.client_domain}/api/partner/threads/{thread.api_id}/messages"
    headers = _olx_headers(user)

    payload = {"text": text}
    if files:
        payload.update({
            "text": text or "files",
            "attachments": [{"url": file.get("source_link")} for file in files]
        })

    response = requests.post(api_url, headers=headers, json=payload)

    if response.status_code == 401:
        refresh_token(user.olx_id)
        user.refresh_from_db(fields=["access_token"])
        headers = _olx_headers(user)
        response = requests.post(api_url, headers=headers, json=payload)

    if response.status_code != 200:
        try:
            error = response.json().get("error", {})
            error_text = error.get("detail") or error.get("title") or response.text
        except ValueError:
            error_text = response.text
        raise Exception(f"OLX send message failed: {response.status_code} {error_text}")

    # Do not echo our own message back to the CRM on the next poll.
    message = response.json().get("data") or {}
    thread.thread_uuid = thread.thread_uuid or message.get("thread_uuid")
    _remember_last_message(thread, message)
    thread.save()
    return response.json()


@shared_task(queue='olx')
def get_threads(olx_user_id):
    try:
        user = OlxUser.objects.get(olx_id=olx_user_id)
        crm = knot_crm.target(user.knot)
        if not crm:
            deactivate_task(olx_user_id)
            logger.info(f"OLX task deactivated for user {olx_user_id}: line is not connected.")
            return

        if user.knot.date_end and timezone.now() > user.knot.date_end:
            deactivate_task(olx_user_id)
            logger.info(f"OLX task deactivated for user {olx_user_id}: tariff expired.")
            return

        base_url = f"https://www.{user.olxapp.client_domain}"
        headers = _olx_headers(user)
        response, threads = _list_threads(base_url, headers)
        if user.status != response.status_code:
            user.status = response.status_code
            user.save()

        if response.status_code == 401:
            refresh_token(olx_user_id)
            return
        if response.status_code != 200:
            raise Exception(f"Failed to retrieve threads {user.olx_id}. Response status: {response.status_code}")

        for data in threads:
            unread_count = data.get("unread_count", 0)
            total_count = int(data.get("total_count") or 0)
            thread, created = _sync_thread(user, data)
            thread_url = f"{base_url}/api/partner/threads/{thread.api_id}"
            advert_url = f"{base_url}/d/{data.get('advert_id')}/"
            if not created and thread.total_count == total_count:
                if unread_count:
                    requests.post(f"{thread_url}/commands", headers=headers, json={"command": "mark-as-read"})
                continue

            user_name = None
            user_info = requests.get(f"{base_url}/api/partner/users/{thread.interlocutor_id}", headers=headers)
            if user_info.status_code == 200:
                user_name = user_info.json().get("data", {}).get("name")
            messages = requests.get(f"{thread_url}/messages", headers=headers)
            if messages.status_code != 200:
                continue

            messages = sorted(messages.json().get("data", []), key=_message_order)
            thread.total_count = total_count
            if not messages:
                thread.save(update_fields=["total_count"])
                continue

            if created and unread_count == 0:
                _remember_last_message(thread, messages[-1])
                thread.save()
                continue

            for message in _new_messages(thread, messages):
                message_type = message.get("type")
                if created and not (message_type == "received" and not message.get("is_read")):
                    continue
                if message_type not in ("received", "sent"):
                    continue
                extra = {"manager_id": 0} if message_type == "sent" else {"message_id": message.get("uuid") or message.get("id")}
                crm.send_message(
                    None,
                    message.get("text"),
                    pushName=user_name,
                    attachments=_crm_files(crm, message, headers),
                    chat_id=thread.crm_chat_id,
                    chat_url=advert_url,
                    user_id=thread.interlocutor_id,
                    **extra,
                )

            _remember_last_message(thread, messages[-1])
            thread.save()
            requests.post(f"{thread_url}/commands", headers=headers, json={"command": "mark-as-read"})

    except OlxUser.DoesNotExist:
        logger.debug(f"User with ID {olx_user_id} does not exist.")
    except Exception as e:
        raise Exception(f"OLX threads for user {olx_user_id}: {e}")        
