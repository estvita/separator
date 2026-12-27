from .production import *


INSTALLED_APPS = [
    "wagtail.contrib.forms",
    "wagtail.contrib.redirects",
    "wagtail.contrib.simple_translation",
    "django.contrib.sitemaps",
    "django_recaptcha",
    "wagtail.embeds",
    "wagtail.sites",
    "wagtail.users",
    "wagtail.snippets",
    "wagtail.documents",
    "wagtail.images",
    "wagtail.search",
    "wagtail.admin",
    "wagtail.locales",
    "wagtail.api.v3",
    "wagtail",
    "modelcluster",
    "taggit",
    "wagtailcodeblock",
    "wagtail.contrib.typed_table_block",
    "hijack",
    "hijack.contrib.admin",
    "health_check",
    "separator.home",
] + INSTALLED_APPS + [
    "allauth.idp.oidc",
]

MIDDLEWARE = MIDDLEWARE + [
    "separator.home.middleware.FlexibleRedirectMiddleware",
    "separator.home.middleware.WagtailApiAccessMiddleware",
    "hijack.middleware.HijackUserMiddleware",
]

ACCOUNT_FORMS = {
    **ACCOUNT_FORMS,
    "signup": "separator.users.forms.VendorSignupForm",
}

RECAPTCHA_PUBLIC_KEY = env("RECAPTCHA_PUBLIC_KEY", default="")
RECAPTCHA_PRIVATE_KEY = env("RECAPTCHA_PRIVATE_KEY", default="")
HEALTH_CHECK_TOKEN = env("HEALTH_CHECK_TOKEN", default="health_check")

# Login of AI agents to the MCP server (separator/home/mcp/auth.py). Any agent registers itself and gets a token
# after its user presses "Allow". The only scope is not "openid": no ID tokens, so no signing key is needed.
IDP_OIDC_ADAPTER = "separator.home.mcp.auth.Adapter"
IDP_OIDC_SCOPE_CHOICES = ["mcp"]
IDP_OIDC_DEFAULT_SCOPES = ["mcp"]
IDP_OIDC_CIMD_ENABLED = True
IDP_OIDC_DCR_ENABLED = True
IDP_OIDC_DCR_REQUIRES_INITIAL_ACCESS_TOKEN = False
# An agent that was not used for this long has to be allowed again.
IDP_OIDC_REFRESH_TOKEN_EXPIRES_IN = 90 * 24 * 3600

# The mcp library writes several INFO lines per request; mcp/server.py logs every call itself.
LOGGING["loggers"] = {**LOGGING.get("loggers", {}), "mcp": {"level": "WARNING"}}

TEMPLATES[0]["OPTIONS"]["context_processors"] += [
    "wagtail.contrib.settings.context_processors.settings",
    "separator.home.context.internal_domains",
]

WAGTAIL_SITE_NAME = env("WAGTAIL_SITE_NAME", default="separator Site")
WAGTAILADMIN_BASE_URL = env("WAGTAILADMIN_BASE_URL", default="https://example.com")
WAGTAIL_CMS_URL = env("WAGTAIL_CMS_URL", default="cms/")
WAGTAILEMBEDS_RESPONSIVE_HTML = True
WAGTAILAPI_BASE_URL = env("WAGTAILAPI_BASE_URL", default=WAGTAILADMIN_BASE_URL)
WAGTAILAPI_LIMIT_MAX = env.int("WAGTAILAPI_LIMIT_MAX", default=100)
WAGTAILAPI_DOCS_ENABLED = env.bool("WAGTAILAPI_DOCS_ENABLED", default=True)
WAGTAIL_FRONTEND_LOGIN_URL = LOGIN_URL
WAGTAILADMIN_LOGIN_URL = LOGIN_URL
WAGTAILDOCS_EXTENSIONS = [
    "csv",
    "docx",
    "key",
    "odt",
    "pdf",
    "pptx",
    "rtf",
    "txt",
    "xlsx",
    "zip",
]

WAGTAIL_I18N_ENABLED = True


WAGTAIL_CONTENT_LANGUAGES = LANGUAGES = [
    ('en', "English"),
    ('ru', "Russian"),
]
