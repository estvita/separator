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
] + INSTALLED_APPS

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
# Finds a word in any of its forms; the russian configuration of PostgreSQL stems English words too.
WAGTAILSEARCH_BACKENDS = {
    "default": {"BACKEND": "wagtail.search.backends.database", "SEARCH_CONFIG": "russian"},
}


WAGTAIL_CONTENT_LANGUAGES = LANGUAGES = [
    ('en', "English"),
    ('ru', "Russian"),
]
