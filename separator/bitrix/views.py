import json
import uuid
import logging
import requests
from datetime import timedelta
from urllib.parse import urlparse

from django.db.models import Q
from django.contrib import messages
from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET
from django.utils.translation import gettext as _
from redis.exceptions import RedisError

from . import auth as bitrix_auth
from . import frames
from . import placement_session
from .crest import call_method
from separator.users.tasks import assign_site
from .tasks import call_api
from .utils import get_b24_user, get_instances, get_app, get_line_app_instance
from .forms import BitrixPortalForm, VerificationCodeForm
import separator.bitrix.placements as placements
from .models import AppInstance, Bitrix, VerificationCode, Line
from .events import save_event
from .models import User as B24_user

from separator.decorators import login_message_required
from separator.knot import jobs as knot_jobs

from django.contrib.auth import login, logout
from django.contrib.auth.views import redirect_to_login
logger = logging.getLogger("django")



def link_ojects(portal: Bitrix, user):
    if not portal.owner:
        portal.owner = user
        portal.save()
    AppInstance.objects.filter(portal=portal, owner__isnull=True).update(owner=user)


def link_portal(request, code):
    try:
        uuid_code = uuid.UUID(code)
        verification = VerificationCode.objects.get(code=uuid_code)
        portal = verification.portal
        user = request.user

        if not portal:
            messages.error(request, _("Portal not found by code."))
            return

        if verification.is_valid():
            verification.delete()
            link_ojects(portal, user)
            messages.success(request, _("Portal and related apps successfully linked to you."))
        else:
            messages.error(request, _("Verification code expired."))
    except (VerificationCode.DoesNotExist, ValueError):
        messages.error(request, _("Invalid verification code."))


@login_message_required(code="bitrix")
def portals(request):
    user_portals = Bitrix.objects.filter(
        Q(users__owner=request.user) | Q(owner=request.user)
    ).distinct()
    portal_form = BitrixPortalForm()
    verification_form = VerificationCodeForm()
    b24_admin = B24_user.objects.filter(owner=request.user, admin=True).first()

    if request.method == "POST":
        if "send_code" in request.POST:
            portal_form = BitrixPortalForm(request.POST)
            if portal_form.is_valid():
                portal_address = portal_form.cleaned_data["portal_address"]
                try:
                    portal = Bitrix.objects.get(domain=portal_address, owner=None)
                    verification = VerificationCode.objects.filter(portal=portal).first()

                    if verification and verification.is_valid():
                        code = verification.code
                    else:
                        code = uuid.uuid4()
                        if verification:
                            verification.code = code
                            verification.expires_at = timezone.now() + timedelta(days=1)
                            verification.save()
                        else:
                            VerificationCode.objects.create(
                                portal=portal,
                                code=code,
                                expires_at=timezone.now() + timedelta(days=1),
                            )

                    appinstance = AppInstance.objects.filter(portal=portal).first()

                    payload = {
                        "message": _("Для привязки портала перейдите по ссылке https://{site}/portals/?code={code}").format(site=appinstance.app.site, code=code),
                        "USER_ID": b24_admin.user_id,
                    }

                    call_method(appinstance, "im.notify.system.add", payload)

                    messages.success(
                        request, _("Код подтверждения отправлен на ваш портал Bitrix24.")
                    )
                except Bitrix.DoesNotExist:
                    messages.error(request, _("Портал не найден или уже закреплен за другим пользователем."))
        
        elif "confirm" in request.POST:
            verification_form = VerificationCodeForm(request.POST)
            if verification_form.is_valid():
                code = verification_form.cleaned_data["confirmation_code"]
                link_portal(request, code)

    elif request.method == "GET":
        code = request.GET.get("code")
        if code:
            link_portal(request, code)

    return render(
        request,
        "bitrix/portals.html",
        {
            "user_portals": user_portals,
            "portal_form": portal_form,
            "verification_form": verification_form,
        },
    )


def get_owner(request, app, install, portal=None):
    """Return the linked local user or a response starting account linking.

    app and install must come from get_app() for this request's AUTH_ID and member_id.
    """
    protocol = request.GET.get("PROTOCOL")
    data = request.POST
    auth_id = data.get("AUTH_ID")
    refresh_id = data.get("REFRESH_ID")
    proto = "https" if protocol == "1" else "http"
    if not app.autologin:
        return None, None

    if not portal:
        portal, created = Bitrix.objects.get_or_create(
            member_id=install["member_id"],
            defaults={
                "domain": install["domain"],
                "protocol": proto,
            }
        )

    b24_user = get_b24_user(app, portal, auth_id, refresh_id)
    if not b24_user.owner_id:
        return None, redirect(bitrix_auth.create_link(request, app, b24_user))

    owner_user = b24_user.owner
    if not owner_user.is_active:
        raise ValueError(_("This account is inactive."))

    if not portal.owner:
        portal.owner = owner_user
        portal.save()

    return owner_user, None


def autologin_owner(request, app, user, redirect_url=None):
    should_login = user and (not request.user.is_authenticated or request.user != user)
    if should_login and app.autologin and user.is_active:
        if request.user.is_authenticated:
            logout(request)
        try:
            login(request, user, backend='django.contrib.auth.backends.ModelBackend')
            assign_site(request, user)
        except Exception:
            if redirect_url:
                return redirect(redirect_url)
    return None


@never_cache
@require_GET
def bitrix_link(request, token):
    try:
        data = bitrix_auth.get_link(token, request)
        if not request.user.is_authenticated:
            return redirect_to_login(request.path, reverse("account_login"))
        if data.get("confirmed_user_id") != request.user.pk:
            return redirect_to_login(request.path, reverse("account_reauthenticate"))
        app, portal = bitrix_auth.complete_link(token, request.user)
        return redirect(bitrix_auth.finish_link(request, token, request.user, app, portal))
    except bitrix_auth.LinkError as exc:
        messages.error(request, str(exc))
        return render(request, "base.html", status=400)
    except RedisError:
        messages.error(request, _("Account linking is temporarily unavailable. Open the application again later."))
        return render(request, "base.html", status=503)


@csrf_exempt
def process_placement(request):
    """Placements of the Bitrix24 app (docs/placements.md): Bitrix24 opens them with AUTH_ID, and their pages post
    actions with the placement token instead."""
    service = request.GET.get("service")
    action = placement_session.is_action(request)
    try:
        if action:
            if service == "waba":
                return placements.WabaPlacementModule.action(request)
            if service == "templates":
                return placements.templates_action(request)
            return placements.settings_connector_action(request)

        data = request.POST
        try:
            app, install = get_app(data.get("AUTH_ID"), data.get("member_id"))
        except Exception as e:
            messages.error(request, e)
            return redirect("/")
        frames.allow_portal(request, install, request.GET.get("PROTOCOL"))
        portal = Bitrix.objects.filter(member_id=data.get("member_id")).first()
        if app.save_events:
            save_event(app, portal, data)
        appinstance = AppInstance.objects.filter(app=app, portal=portal).first() if portal else None
        if service == "templates":
            return placements.templates(request, appinstance)
        if service == "waba":
            return placements.WabaPlacementModule(appinstance).render(request)

        try:
            user, owner_redirect = get_owner(request, app, install, portal=portal)
        except Exception as e:
            messages.error(request, e)
            return redirect("/")
        if owner_redirect:
            return owner_redirect
        login_redirect = autologin_owner(request, app, user)
        if login_redirect:
            return login_redirect
        if data.get("PLACEMENT") == "SETTING_CONNECTOR":
            return placements.settings_connector(request, user)
        return redirect("/")

    except Exception as e:
        if action and service in ("waba", "templates"):
            return JsonResponse({"ok": False, "error": str(e)})
        return HttpResponse(str(e))


@never_cache
@require_GET
def placement_job(request, key):
    """Outcome of a placement action's Celery job (separator.knot.jobs), polled by static/js/placement.js."""
    return JsonResponse(knot_jobs.state(key))

def save_portal_protocol(install, response):
    """Save the protocol the portal has just answered over; without it the portal's REST is called over https."""
    protocol = urlparse(response.url).scheme
    Bitrix.objects.update_or_create(
        member_id=install["member_id"],
        defaults={"protocol": protocol},
        create_defaults={"domain": install["domain"], "protocol": protocol},
    )


@csrf_exempt
def app_install(request):
    if request.method == "HEAD":
        return HttpResponse("ok")

    protocol = request.GET.get("PROTOCOL")
    data = request.POST
    auth_id = data.get("AUTH_ID")

    try:
        # The installation page runs before BX24.installFinish(), so INSTALLED is still false.
        app, install = get_app(auth_id, data.get("member_id"), require_installed=False)
    except Exception as e:
        messages.error(request, e)
        return redirect("/")
    frames.allow_portal(request, install, protocol)
    domain = install["domain"]

    payload = {
        "event": "ONAPPINSTALL",
        "HANDLER": app.get_bitrix_handler_url(),
        "auth": auth_id,
    }

    request.session["installed_app"] = app.name
    try:
        proto = "https" if protocol == "1" else "http"
        response = requests.post(f"{proto}://{domain}/rest/event.bind", json=payload, timeout=25)
        response.raise_for_status()
    except requests.RequestException as e:
        # Check if it's a specific API error response
        if e.response is not None:
            try:
                resp = e.response.json()
                error_description = resp.get("error_description", "")
                if "Handler already binded" in error_description:
                    save_portal_protocol(install, e.response)
                    return render(request, "bitrix/install_finish.html")
                error_detail = f"Status: {e.response.status_code}, Response: {resp}"
            except ValueError:
                error_detail = f"Status: {e.response.status_code}, Body: {e.response.text[:200]}"
        else:
            # Connection errors, Timeouts, etc.
            error_detail = str(e)

        messages.error(request, f"Installation failed. Error connecting to Bitrix ({domain}): {error_detail}")
        return redirect("/")

    save_portal_protocol(install, response)
    return render(request, "bitrix/install_finish.html")


@csrf_exempt
def app_settings(request):
    if request.method == "POST":
        data = request.POST
        auth_id = data.get("AUTH_ID")
        member_id = data.get("member_id")
        try:
            app, install = get_app(auth_id, member_id)
        except Exception as e:
            messages.error(request, e)
            return redirect("/")
        frames.allow_portal(request, install, request.GET.get("PROTOCOL"))
        try:
            portal = Bitrix.objects.filter(member_id=member_id).first()
            # if portal.domain != domain:
            #     portal.domain = domain
            #     portal.save()
        except Exception:
            pass

        placement = data.get("PLACEMENT")
        request.session['b24_data'] = {"member_id": member_id}
        # legacy support for old placement handler url
        if placement == "SETTING_CONNECTOR":
            return process_placement(request)
        
        elif placement == "DEFAULT":
            app_url = app.page_url
            try:
                user, owner_redirect = get_owner(request, app, install, portal=portal)
            except Exception as e:
                messages.error(request, e)
                return redirect("/")

            if owner_redirect:
                return owner_redirect
            if not portal:
                portal = Bitrix.objects.filter(member_id=member_id).first()
            if user and portal:
                link_ojects(portal, user)

            installed_app = request.session.pop("installed_app", None)
            login_redirect = autologin_owner(request, app, user, redirect_url=app_url)
            if login_redirect:
                return login_redirect
            bitrix_auth.prepare_app_open(request, app, user, installed_app=installed_app)
            return render(request, "bitrix/cookie_test.html", {"app_url": app_url})
        else:
            return portals(request)
    elif request.method == "HEAD":
        return HttpResponse("ok")
    elif request.method == "GET":
        return portals(request)


@login_required
def portal_detail(request, portal_id):
    """Отображение и редактирование данных портала"""
    portals, lines = get_instances(request)
    b24_user = B24_user.objects.filter(owner=request.user, bitrix__id=portal_id).first()
    portal = portals.filter(id=portal_id).first()
    lines = list(lines.filter(portal=portal))
    connectors = {}
    for binding in Line.objects.filter(portal=portal, connector__isnull=False).select_related("connector"):
        connectors.setdefault(binding.line_id, []).append(str(binding.connector))
    for line in lines:
        line.connector_names = ", ".join(connectors.get(line.line_id, []))
    app_instances = portal.installations.select_related("app", "owner").order_by("app__name") if portal else []
    feature_grants = portal.feature_grants.select_related("feature").prefetch_related("feature__apps").order_by(
        "feature__name", "feature__code"
    ) if portal else []
    
    if request.method == 'POST':
        if b24_user and b24_user.admin:
            portal.save()
            for line in lines:
                app_instance = get_line_app_instance(line)
                if request.POST.get(f"delete_line_{line.id}") == 'on':
                    if app_instance:
                        call_api.delay(app_instance.id, "imopenlines.config.delete", {"CONFIG_ID": line.line_id})
                    Line.objects.filter(portal=portal, line_id=line.line_id).delete()
                    continue
                new_name = request.POST.get(f"line_name_{line.id}")
                if new_name is not None and new_name != line.name:
                    Line.objects.filter(portal=portal, line_id=line.line_id).update(name=new_name)
                    if app_instance:
                        payload = {
                            "CONFIG_ID": line.line_id,
                            "PARAMS": {
                                "LINE_NAME": new_name
                            }
                        }
                        call_api.delay(app_instance.id, "imopenlines.config.update", payload)
            
        else:
            messages.error(request, _('Administrator rights are required to edit the portal.'))
        
        return redirect('portal_detail', portal_id=portal_id)
    
    return render(request, 
                  'bitrix/portal_detail.html', 
                  {
                      'portal': portal,
                      'open_lines': lines,
                      'app_instances': app_instances,
                      'feature_grants': feature_grants,
                      })
