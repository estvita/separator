"""/.well-known/security.txt (RFC 9116): where to report a vulnerability."""

from datetime import timedelta

from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.http import require_safe

CONTACT = "https://github.com/estvita/separator/issues/new"
# The RFC requires Expires and advises less than a year; counted from the request, it never goes stale.
VALID_FOR = timedelta(days=180)


@require_safe
def security_txt(request):
    expires = timezone.now() + VALID_FOR
    return HttpResponse(
        f"Contact: {CONTACT}\nExpires: {expires:%Y-%m-%dT00:00:00Z}\n",
        content_type="text/plain; charset=utf-8",
    )
