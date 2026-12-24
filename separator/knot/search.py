from django.core.paginator import Paginator
from django.db.models import Q

LINE_FIELDS = ("knot__line__name", "knot__line__line_id", "knot__line__portal__domain",
               "knot__amo_source__installation__account__domain")
PER_PAGE = 10


def channel_page(request, queryset, fields):
    """Filter channels by the `q` / `free` GET params and return (page, q, free)."""
    q = (request.GET.get("q") or "").strip()
    free = request.GET.get("free") == "1"
    if q:
        condition = Q()
        for field in (*fields, *LINE_FIELDS):
            condition |= Q(**{f"{field}__icontains": q})
        queryset = queryset.filter(condition)
    if free:
        queryset = queryset.filter(
            knot__line__isnull=True, knot__amo_source__isnull=True, knot__twenty_account__isnull=True
        )
    page = Paginator(queryset.distinct(), PER_PAGE).get_page(request.GET.get("page"))
    return page, q, free
