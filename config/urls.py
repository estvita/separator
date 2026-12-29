# ruff: noqa
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include
from django.urls import path
from django.views.generic import RedirectView, TemplateView
from django.views import defaults as default_views
from drf_spectacular.views import SpectacularAPIView
from drf_spectacular.views import SpectacularSwaggerView
from rest_framework.authtoken.views import obtain_auth_token

from separator.knot import media as knot_media
from separator.mcp import auth as mcp_auth
from separator.bitrix.api.views import SmsViewSet, BizprocViewSet
from separator.olx.api.views import OlxAuthorizationAPIView
from separator.security_txt import security_txt
from separator.waba.api.views import partner_graph_proxy
from separator.amo.views import hook as amo_hook
from separator.twenty.views import TwentyReadView, TwentySendView, TwentyStatusView, TwentyTemplatesView
from separator.twenty.phone import TwentyPhoneDialView, TwentyPhoneTicketView
from separator.twenty.connect import activate_connection, disconnect_connection, redeem_connection, start_connection
from django.conf.urls.i18n import i18n_patterns

# Service: admin, language switch, well-known addresses, media
urlpatterns = [
    # Django Admin, use {% url 'admin:index' %}
    path(settings.ADMIN_URL, admin.site.urls),
    path("i18n/", include("django.conf.urls.i18n")),
    path(".well-known/security.txt", security_txt),
    # Password managers open the password form by this address
    path(".well-known/change-password", RedirectView.as_view(pattern_name="account_change_password")),
    # Files passed to CRMs by link: local temp files and channel files fetched on request
    path("media/temp/", knot_media.serve),
    # Media files
    *static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT),
]

# Cabinet: user pages, Russian without a prefix, English under /en/. Paths of the default language have no prefix,
# so the external ones among them keep working as listed in separator/tests/compat/external_urls.txt.
i18n_app_patterns = [
    path("users/", include("separator.users.urls", namespace="users")),
    path("users/agents/", mcp_auth.agents, name="agents"),
    path("accounts/messenger/", include("separator.users.messenger_urls")),
    path("accounts/telegram/", include("separator.telegram.login_urls")),
    path("accounts/", include("allauth.urls")),
    path("waba/", include("separator.waba.urls")),
    path("waweb/", include("separator.waweb.urls")),
    path("bitbot/", include("separator.bitbot.urls")),
    path("telegram/", include("separator.telegram.urls")),
    path("olx/", include("separator.olx.urls")),
    # amoCRM: installations; also OAuth redirect, widget, email link, call recordings (external)
    path("amo/", include("separator.amo.urls")),
    path("twenty/", include("separator.twenty.urls")),
    # Bitrix24: portals/; also app-install/, app-settings/, placement/, bitrix/link/ (external, kept at the root)
    path("", include("separator.bitrix.urls")),
]

if settings.ASTERX_SERVER:
    i18n_app_patterns.append(
        path("asterx/", include("separator.asterx.urls")),
    )
else:
    i18n_app_patterns.append(
        path("asterx/", TemplateView.as_view(template_name="asterx/disabled.html")),
    )

urlpatterns += i18n_patterns(
    *i18n_app_patterns,
    prefix_default_language=False,
)

# API and hooks: external systems, no language prefix. Exact paths go before the api_router include, whose
# viewsets also match api/<prefix>/<pk>/ (api/bitrix/sms/ would be read as a portal pk).
urlpatterns += [
    # WhatsApp Business: partner apps Graph API proxy
    path(
        "api/waba/partner/<str:object_id>/<path:endpoint>",
        partner_graph_proxy,
        name="waba-partner-graph-proxy",
    ),
    path(
        "api/waba/partner/<str:object_id>",
        partner_graph_proxy,
        name="waba-partner-graph-object-proxy",
    ),
    # Bitrix24: SMS provider and business process robots
    path("api/bitrix/sms/", SmsViewSet.as_view({"post": "create"}), name="sms"),
    path("api/bitrix/bizproc/", BizprocViewSet.as_view({"post": "create"}), name="bizproc"),
    # OLX: OAuth redirect_uri
    path(
        "api/olx/authorization/",
        OlxAuthorizationAPIView.as_view(),
        name="olx-authorization",
    ),
    # amoCRM integration webhook URL: GET disconnect hook, POST Chats API hook (manager messages)
    path("api/amo/", amo_hook, name="amo-hook"),
    path("api/twenty/send/", TwentySendView.as_view(), name="twenty-send"),
    path("api/twenty/read/", TwentyReadView.as_view(), name="twenty-read"),
    path("api/twenty/templates/", TwentyTemplatesView.as_view(), name="twenty-templates"),
    path("api/twenty/connect/status/", TwentyStatusView.as_view(), name="twenty-connect-status"),
    path("api/twenty/phone/ticket/", TwentyPhoneTicketView.as_view(), name="twenty-phone-ticket"),
    path("api/twenty/phone/dial/", TwentyPhoneDialView.as_view(), name="twenty-phone-dial"),
    path("api/twenty/connect/start/", start_connection, name="twenty-connect-start"),
    path("api/twenty/connect/redeem/", redeem_connection, name="twenty-connect-redeem"),
    path("api/twenty/connect/activate/", activate_connection, name="twenty-connect-activate"),
    path("api/twenty/connect/disconnect/", disconnect_connection, name="twenty-connect-disconnect"),
    # DRF auth token
    path("api/auth-token/", obtain_auth_token),
    path("api/schema/", SpectacularAPIView.as_view(), name="api-schema"),
    path(
        "api/docs/",
        SpectacularSwaggerView.as_view(url_name="api-schema"),
        name="api-docs",
    ),
    # Webhooks of channels and Bitrix24 events: api/bitrix/, api/waba/, api/waweb/, api/telegram/, api/asterx/, api/ext/
    path("api/", include("config.api_router")),
    # MCP server for AI agents and their login: mcp, identity/o/, .well-known/
    path("", include("separator.mcp.urls")),
]

if "separator.home" in settings.INSTALLED_APPS:
    from separator.home.urls import urlpatterns as home_urlpatterns

    urlpatterns += home_urlpatterns

else:
    urlpatterns = i18n_patterns(
        path("", TemplateView.as_view(template_name="base.html"), name="home"),
        prefix_default_language=False,
    ) + urlpatterns

if settings.DEBUG:
    # This allows the error pages to be debugged during development, just visit
    # these url in browser to see how these error pages look like.
    urlpatterns += [
        path(
            "400/",
            default_views.bad_request,
            kwargs={"exception": Exception("Bad Request!")},
        ),
        path(
            "403/",
            default_views.permission_denied,
            kwargs={"exception": Exception("Permission Denied")},
        ),
        path(
            "404/",
            default_views.page_not_found,
            kwargs={"exception": Exception("Page not Found")},
        ),
        path("500/", default_views.server_error),
    ]
    if "debug_toolbar" in settings.INSTALLED_APPS:
        import debug_toolbar

        urlpatterns = [path("__debug__/", include(debug_toolbar.urls))] + urlpatterns


admin.site.site_header = "separator.biz"
admin.site.site_title = "Admin Portal"
admin.site.index_title = "Welcome to Admin Portal"
