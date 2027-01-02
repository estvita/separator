"""Public tools of the MCP server (separator/mcp/tools.py): prices and pages of the site whose address the agent was
given. They work without a login and show only what the site shows to every visitor."""

import re
from textwrap import indent
from urllib.parse import urljoin

from bs4 import BeautifulSoup, NavigableString
from django.apps import apps
from django.db.models import Q
from django.utils import translation
from wagtail.blocks import StreamValue
from wagtail.models import Page, Site
from wagtail.rich_text import expand_db_html

from .data import plain_value
from .tools import Refused, Tool, string


SEARCH_LIMIT = 10
SNIPPET_LENGTH = 300
# Controls of the page templates (home/blocks/) and what has no text of its own.
NOT_TEXT = "script, style, link, img, button, select, input, .tariff-filters, .subpages-block__header, .subpages-block__date"
BLOCKS = {"p", "div", "section", "blockquote", "details", "summary", "figure", "hr"}
HEADINGS = {f"h{level}": "#" * level for level in range(1, 7)}


# Text of a page -----------------------------------------------------------------------------------


def _table(table, base_url):
    rows = []
    for row in table.find_all("tr"):
        cells = [_markdown(cell, base_url).replace("\n", " ").strip() for cell in row.find_all(["th", "td"])]
        rows.append(f"| {' | '.join(cells)} |")
        if len(rows) == 1:
            rows.append("|" + " --- |" * len(cells))
    return "\n".join(rows)


def _list(node, base_url):
    items = []
    for number, item in enumerate(node.find_all("li", recursive=False), 1):
        mark = f"{number}. " if node.name == "ol" else "- "
        text = re.sub(r"\n{2,}", "\n", _markdown(item, base_url).strip())
        items.append(mark + indent(text, " " * len(mark)).lstrip())
    return "\n".join(items)


def _markdown(node, base_url):
    parts = []
    for child in node.children:
        if isinstance(child, NavigableString):
            if type(child) is NavigableString:  # not a comment
                parts.append(re.sub(r"\s+", " ", child))
        elif child.name == "br":
            parts.append("\n")
        elif child.name == "pre":
            parts.append(f"\n\n```\n{child.get_text().strip()}\n```\n\n")
        elif child.name == "table":
            parts.append(f"\n\n{_table(child, base_url)}\n\n")
        elif child.name in ("ul", "ol"):
            parts.append(f"\n\n{_list(child, base_url)}\n\n")
        elif child.name == "iframe":
            parts.append(f"\n\n{urljoin(base_url, child.get('src', ''))}\n\n")
        else:
            text = _markdown(child, base_url)
            if child.name == "a" and child.get("href") and text.strip():
                text = f"[{text.strip()}]({urljoin(base_url, child['href'])})"
            elif child.name in HEADINGS and text.strip():
                text = f"\n\n{HEADINGS[child.name]} {text.strip()}\n\n"
            elif child.name in BLOCKS:
                text = f"\n\n{text.strip()}\n\n"
            parts.append(text)
    return "".join(parts)


def to_markdown(html, base_url):
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select(NOT_TEXT):
        node.decompose()
    return re.sub(r"[ \t]*\n(?:[ \t]*\n)+", "\n\n", _markdown(soup, base_url)).strip()


def page_text(page, request):
    """What the page itself says, as Markdown: the same blocks as on the site, without its menu and footer."""
    html = []
    for name in ("intro", "body"):  # of every page model in home/models.py
        value = getattr(page, name, None)
        if isinstance(value, StreamValue):
            html.append(value.render_as_block({"request": request, "page": page}))
        elif value:
            html.append(expand_db_html(value))
    html = "\n".join(html)
    if hasattr(page, "with_prices"):  # home/prices.py: marks of prices in the texts
        html = page.with_prices(html)
    return to_markdown(html, page.get_full_url(request))


# Tools --------------------------------------------------------------------------------------------


def _pages(request):
    """Pages every visitor of this site can open, in all its languages."""
    site = Site.find_for_request(request)
    if site is None:
        return Page.objects.none()
    of_the_site = Q()
    for root in site.root_page.get_translations(inclusive=True):
        of_the_site |= Q(path__startswith=root.path)
    return Page.objects.live().public().filter(of_the_site)


def _in_its_language(page):
    return translation.override(page.locale.language_code)


def _find(request, query):
    """The pages with every word of the query, then those with any of them."""
    pages = _pages(request)
    found = {page.pk: page for operator in ("and", "or") for page in pages.search(query, operator=operator)[:SEARCH_LIMIT]}
    return list(found.values())[:SEARCH_LIMIT]


def _search(call, arguments):
    results = []
    for page in _find(call.request, arguments["query"]):
        page = page.specific
        with _in_its_language(page):
            snippet = page.search_description or page_text(page, call.request)
            results.append({
                "id": str(page.pk), "title": page.title, "url": page.get_full_url(call.request),
                "snippet": snippet[:SNIPPET_LENGTH],
            })
    return {"results": results}


def _fetch(call, arguments):
    page = _pages(call.request).filter(pk=int(arguments["id"])).first()
    if page is None:
        raise Refused("page_not_found", "No such page on this site; take the id from search")
    page = page.specific
    with _in_its_language(page):
        return {
            "id": str(page.pk), "title": page.title, "text": page_text(page, call.request),
            "url": page.get_full_url(call.request),
            "metadata": {"language": page.locale.language_code, "updated_at": plain_value(page, "last_published_at")},
        }


def _price_list(call, arguments):
    Tariff = apps.get_model("home", "Tariff")
    site = Site.find_for_request(call.request)
    tariffs = Tariff.objects.filter(site__domain=site.hostname if site else None, service__isnull=False)
    return {"prices": [
        {
            "service": tariff.service.name, "service_code": tariff.service.code,
            "price": plain_value(tariff, "price"), "currency": tariff.currency,
            "duration": tariff.duration, "period": tariff.period,
            "is_trial": tariff.is_trial, "self_hosted": tariff.self_hosted, "description": tariff.description,
        }
        for tariff in tariffs.select_related("service").order_by("service__name", "price", "pk")
    ]}


SITE_TOOLS = {
    "price_list": Tool(
        _price_list, None,
        "List the public prices of this site, all of them. It needs no sign-in.\n"
        "Use this when the user asks what the services cost. These are list prices: what a signed-in client pays is in "
        "client_read billing_connections and invoices. Prices of Meta for messages and of Bitrix24 are not here.\n"
        "Returns prices: service, price, currency (null for a free trial), duration and period (1 month, 1 year, 7 day; "
        "no period or duration 0: a one-time service), is_trial (free trial), self_hosted (a version for the client's "
        "own server), description.\n"
        "Errors: invalid_arguments.",
        {}, title="Prices: list",
    ),
    "search": Tool(
        _search, None,
        "Search the help articles, service pages and company pages of this site. It needs no sign-in.\n"
        "Use this when the user asks how to connect, set up or use a service, what it can do, or about the company. The "
        "pages of gulin.kz are in Russian: search in Russian there. Read the page with fetch before you answer, and give "
        "the user its url.\n"
        f"Returns results, the best first, {SEARCH_LIMIT} at most: id (for fetch), title, url, snippet.\n"
        "Errors: invalid_arguments.",
        {"query": string("Words to look for", max_length=300)},
        required=("query",), title="Site pages: search",
    ),
    "fetch": Tool(
        _fetch, None,
        "Read a page of this site: its whole text as Markdown. It needs no sign-in.\n"
        "Use this for a page found by search.\n"
        "Returns id, title, text, url, metadata (language, updated_at).\n"
        "Errors: invalid_arguments, page_not_found.",
        {"id": string("id of a search result", max_length=9, pattern="^[0-9]+$")},
        required=("id",), title="Site pages: read",
    ),
}
