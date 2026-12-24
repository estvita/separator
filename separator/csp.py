"""Pages whose scripts come from installed packages run without the script policy of SECURE_CSP.

Templates of Django admin, Wagtail admin, DRF browsable API and drf-spectacular Swagger UI have <script> tags without
nonce="{{ csp_nonce }}"; under script-src 'nonce-…' 'strict-dynamic' the browser would block all their JS. On these
paths the response keeps every other directive of SECURE_CSP (frame-ancestors with the session's portals included) and
drops script-src, object-src and base-uri.
"""

from django.conf import settings

SCRIPT_DIRECTIVES = ("script-src", "script-src-elem", "script-src-attr", "object-src", "base-uri")


def _exempt_prefixes():
    prefixes = [settings.ADMIN_URL, "api/"]
    cms = getattr(settings, "WAGTAIL_CMS_URL", None)
    if cms:
        prefixes.append(cms)
    return tuple("/" + prefix.lstrip("/") for prefix in prefixes)


class PackageScriptsMiddleware:
    """Goes after ContentSecurityPolicyMiddleware and before FrameAncestorsMiddleware in MIDDLEWARE: it reads the
    policy that FrameAncestorsMiddleware has put on the response."""

    def __init__(self, get_response):
        self.get_response = get_response
        self.prefixes = _exempt_prefixes()

    def __call__(self, request):
        response = self.get_response(request)
        if request.path_info.startswith(self.prefixes):
            policy = getattr(response, "_csp_config", settings.SECURE_CSP)
            response._csp_config = {
                directive: value for directive, value in policy.items() if directive not in SCRIPT_DIRECTIVES
            }
        return response
