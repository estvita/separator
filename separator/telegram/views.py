import logging

import requests
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.urls import reverse
from django.utils.translation import gettext as _

from separator.decorators import login_message_required, user_message
from separator.knot import lines as knot_lines
from separator.knot import search as knot_search
from separator.users import messenger_login

from . import login, manager
from .client import TelegramError
from .models import Bot
from .services import BotOwnedError, connect_bot, disconnect_bot, refresh_profile, set_webhook

logger = logging.getLogger("django")


def _allowed_bots(request, portals):
    return Bot.objects.filter(Q(knot__line__portal__in=portals) | Q(owner=request.user))


@login_message_required(code="telegram")
def telegram_bots(request):
    portals, instances, _lines = knot_lines.available(request, "telegram")
    if not instances:
        user_message(request, "telegram_install")

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "connect":
            try:
                bot = connect_bot(request.user, request.POST.get("token"), request.get_host())
            except (TelegramError, BotOwnedError) as e:
                messages.error(request, _("Bot is not connected: %(error)s") % {"error": e})
                return redirect("telegram-bots")
            messages.success(request, _("Bot @%(bot)s is connected.") % {"bot": bot.username})
            return redirect("telegram-bot", bot_id=bot.bot_id)
        manager_bot = messenger_login.channels(request)["telegram"]
        if action == "create" and manager_bot:
            try:
                return redirect(manager.start_link(manager_bot, request.user, request.get_host()))
            except (TelegramError, requests.RequestException) as e:
                logger.warning("Telegram manager bot unavailable: %s", e)
                messages.error(request, _("Bot creation is unavailable: %(error)s") % {"error": e})
                return redirect("telegram-bots")

    bots = (
        _allowed_bots(request, portals)
        .select_related("knot", "knot__line", "knot__line__portal", "knot__line__connector")
        .order_by("username")
    )
    page_obj, q, free = knot_search.channel_page(request, bots, ("username", "first_name"))
    return render(request, "telegram/bots.html", {
        "page_obj": page_obj,
        "q": q,
        "free": free,
        # The manager bot of the site profile, as for signing in (one query per request).
        "can_create": messenger_login.channels(request)["telegram"] is not None,
    })


@login_message_required(code="telegram")
def telegram_bot(request, bot_id):
    portals, instances, lines = knot_lines.available(request, "telegram")
    bot = get_object_or_404(_allowed_bots(request, portals).select_related("knot"), bot_id=bot_id)

    if request.method == "POST":
        action = request.POST.get("action")
        if bot.owner_id and bot.owner_id != request.user.id:
            messages.error(request, _("This bot is connected by another user"))
        elif action == "link_line":
            try:
                knot_lines.connect(request, request.POST.get("line_id"), bot, "telegram", portals=portals)
            except Exception as e:
                messages.error(request, str(e))
        elif action in ("disconnect", "reconnect"):
            try:
                if action == "disconnect":
                    disconnect_bot(bot)
                else:
                    refresh_profile(bot)
                    set_webhook(bot, request.get_host())
            except (TelegramError, requests.RequestException) as e:
                messages.error(request, f"Telegram: {e}")
        return redirect("telegram-bot", bot_id=bot.bot_id)

    return render(request, "telegram/bot_detail.html", {
        "title": f"Telegram: @{bot.username}",
        "bot": bot,
        "knot": bot.knot,
        "lines": lines,
        "instances": instances,
        "connections": bot.business_connections.order_by("-updated"),
        "back_url": reverse("telegram-bots"),
    })


@login_required
@require_POST
def telegram_link(request):
    """Link Telegram for sign-in: the code page of separator.users.messenger_login with purpose "link"."""
    if not messenger_login.channels(request)["telegram"]:
        raise Http404
    messenger_login.start(request, user=request.user, purpose="link")
    return redirect(f"{reverse('messenger-login')}?channel=telegram")


@login_required
@require_POST
def telegram_unlink(request):
    login.unlink(request)
    return redirect("users:update")
