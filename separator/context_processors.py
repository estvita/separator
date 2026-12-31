import os
import random
from urllib.parse import urlsplit

from django.conf import settings
from django.utils import timezone


def wagtail_hostnames():
    """Hostnames of the Wagtail sites, lowercase, without duplicates.

    From Site.get_site_root_paths(): Wagtail keeps it in the cache and clears it when a Site is saved or deleted,
    so the context processors run no query of their own.
    """
    from wagtail.models import Site

    hostnames = []
    for root_path in Site.get_site_root_paths():
        hostname = urlsplit(root_path.root_url).hostname
        if hostname and hostname not in hostnames:
            hostnames.append(hostname)
    return hostnames


def footer_links_visibility(request):
    hostname = request.get_host().split(':')[0].lower()
    show_footer_links = True

    if 'wagtail.sites' in settings.INSTALLED_APPS or 'wagtailcore' in settings.INSTALLED_APPS:
        try:
            if hostname in wagtail_hostnames():
                show_footer_links = False
        except Exception:
            pass

    return {
        'SHOW_FOOTER_LINKS': show_footer_links
    }

def installed_apps(request):
    return {"INSTALLED_APPS": settings.INSTALLED_APPS}

def site_name(request):
    name = os.environ.get('SITE_NAME', 'separator.biz')
    if 'wagtail' in settings.INSTALLED_APPS or 'wagtail.core' in settings.INSTALLED_APPS:
        try:
            from wagtail.models import Site
            site = Site.find_for_request(request)
            if site and getattr(site, 'site_name', None):
                name = site.site_name
        except Exception:
            pass
    return {'SITE_NAME': name}

def settings_module(request):
    return {"DJANGO_SETTINGS_MODULE": os.environ.get("DJANGO_SETTINGS_MODULE")}

def default_language_code(request):
    from separator.users.models import SiteProfile

    # The same query serves the sign-in channels of the site (separator.users.messenger_login).
    site_profile = SiteProfile.for_request(request)
    return {
        "DEFAULT_LANGUAGE_CODE": getattr(settings, "LANGUAGE_CODE", "en"),
        "HIDE_LANGUAGE_SELECTOR": bool(site_profile and site_profile.hide_language_selector),
        "HIDE_PBX": bool(site_profile and site_profile.hide_pbx),
    }


def site_theme(request):
    """The look of base.html, set for the site in SiteProfile.theme; its styles are in static/css/project.css.

    In a frame (the cabinet inside Bitrix24 or amoCRM) the look is always light. Random gives a visitor the same theme
    for the whole day on every node without a cookie: it follows from the address, the browser and the date.
    """
    from separator.users.models import SiteProfile, Theme

    profile = SiteProfile.for_request(request)
    if profile is None or request.headers.get("Sec-Fetch-Dest") == "iframe":
        theme = Theme.LIGHT
    elif profile.theme == Theme.RANDOM:
        address = request.headers.get("X-Forwarded-For", request.META.get("REMOTE_ADDR", "")).split(",")[0]
        visitor = f"{address} {request.headers.get('User-Agent')} {timezone.localdate()}"
        theme = random.Random(visitor).choice([theme for theme in Theme if theme != Theme.RANDOM])
    else:
        theme = profile.theme
    return {
        "SITE_THEME": str(theme),
        # Bootstrap draws its own components for a light or a dark page.
        "SITE_COLOR_MODE": "dark" if theme in {Theme.DARK, Theme.TERMINAL} else "light",
    }
