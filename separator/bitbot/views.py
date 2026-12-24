from django.views import View
from django.views.generic import ListView
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.forms import formset_factory
from django.contrib.auth.mixins import LoginRequiredMixin
from django.utils.translation import gettext as _
from .models import ChatBot, Connector, Command, CommandLang
from .forms import ChatBotForm, ConnectorForm, CommandCreateForm, CommandLangForm, accessible_connectors
from separator.bitrix.crest import call_method
from separator.bitrix.models import User as BitrixUser, Bitrix, AppInstance
from separator.bitrix.tasks import call_api
from separator.bitrix.utils import register_connector

CommandLangFormSet = formset_factory(CommandLangForm, extra=1, can_delete=True)

def bitrix_bool(value):
    return value == "Y"


def _update_registered_bot(bot, fields):
    response = call_method(
        bot.app_instance,
        "imbot.v2.Bot.update",
        {"botId": bot.bot_id, "fields": fields},
    )
    result = response.get("result") if isinstance(response, dict) else None
    updated_bot = result.get("bot") if isinstance(result, dict) else None
    if not isinstance(updated_bot, dict) or str(updated_bot.get("id")) != str(bot.bot_id):
        raise ValueError("Bitrix24 did not confirm the bot update")


class BotListView(LoginRequiredMixin, ListView):
    model = ChatBot
    template_name = "bitbot/list.html"
    paginate_by = 20

    def get_queryset(self):
        user = self.request.user
        admin_portal_ids = BitrixUser.objects.filter(owner=user, admin=True, active=True).values_list('bitrix_id', flat=True)
        
        qs = ChatBot.objects.filter(
            Q(owner=user) | Q(app_instance__portal__id__in=admin_portal_ids)
        ).select_related("connector", "app_instance", "app_instance__portal").distinct()

        portal_id = self.request.GET.get('portal')
        if portal_id:
            qs = qs.filter(app_instance__portal__id=portal_id)
            
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        admin_portal_ids = BitrixUser.objects.filter(owner=user, admin=True, active=True).values_list('bitrix_id', flat=True)
        
        # Get all bots accessible to user to determine available portals
        base_qs = ChatBot.objects.filter(
            Q(owner=user) | Q(app_instance__portal__id__in=admin_portal_ids)
        ).select_related("app_instance__portal")
        
        portal_ids = base_qs.values_list('app_instance__portal', flat=True).distinct()
        context['portals'] = Bitrix.objects.filter(id__in=portal_ids).order_by('domain')
        context['selected_portal'] = self.request.GET.get('portal')
        return context

class MessengersView(LoginRequiredMixin, View):
    template_name = "bitbot/messengers.html"

    def _get_app_instances(self):
        admin_portal_ids = BitrixUser.objects.filter(
            owner=self.request.user, admin=True, active=True
        ).values_list("bitrix_id", flat=True)
        return AppInstance.objects.filter(
            app__bitbot=True, portal__id__in=admin_portal_ids
        ).select_related("app", "app__site", "portal").order_by("portal__domain")

    def _get_app_instance(self, app_instances, portal_id):
        if portal_id:
            return app_instances.filter(portal__id=portal_id).first()
        return app_instances.first()

    @staticmethod
    def _has_icon(connector):
        return bool(connector.icon) and connector.icon.storage.exists(connector.icon.name)

    @staticmethod
    def _get_registered_codes(app_instance):
        response = call_method(app_instance, "imconnector.list")
        result = response.get("result") if isinstance(response, dict) else None
        if not isinstance(result, dict):
            raise ValueError(response)
        return set(result.keys())

    def get(self, request):
        app_instances = self._get_app_instances()
        app_instance = self._get_app_instance(app_instances, request.GET.get("portal"))
        connectors = []
        if app_instance:
            try:
                registered = self._get_registered_codes(app_instance)
            except Exception:
                registered = set()
                messages.error(request, _("Failed to get connectors from Bitrix24."))
            for connector in app_instance.app.connectors.all().order_by("name"):
                connector.has_icon = self._has_icon(connector)
                connector.registered = connector.code in registered
                connectors.append(connector)
        return render(request, self.template_name, {
            "app_instances": app_instances,
            "app_instance": app_instance,
            "connectors": connectors,
        })

    def post(self, request):
        app_instances = self._get_app_instances()
        app_instance = self._get_app_instance(app_instances, request.POST.get("portal"))
        if not app_instance:
            return redirect("bitbot_messengers")
        redirect_url = f"{reverse('bitbot_messengers')}?portal={app_instance.portal_id}"
        try:
            registered = self._get_registered_codes(app_instance)
        except Exception:
            messages.error(request, _("Failed to get connectors from Bitrix24."))
            return redirect(redirect_url)

        selected_ids = set(request.POST.getlist("connectors"))
        for connector in app_instance.app.connectors.all():
            selected = str(connector.id) in selected_ids
            is_registered = connector.code in registered
            if selected and not is_registered:
                if not self._has_icon(connector):
                    messages.error(request, _("Connector %(name)s has no icon.") % {"name": connector.name})
                    continue
                register_connector(app_instance, connector)
            elif not selected and is_registered:
                call_api.delay(app_instance.id, "imconnector.unregister", {"ID": connector.code})
        messages.success(request, _("Changes sent to Bitrix24."))
        return redirect(redirect_url)


class ConnectorListView(LoginRequiredMixin, ListView):
    model = Connector
    template_name = "bitbot/connectors_list.html"
    paginate_by = 20
    def get_queryset(self):
        return accessible_connectors(self.request.user).select_related("provider")

class ConnectorEditView(LoginRequiredMixin, View):
    template_name = "bitbot/connector_edit.html"
    def _get_connector(self, pk):
        if not pk:
            return None
        return get_object_or_404(accessible_connectors(self.request.user), pk=pk)
    def get(self, request, pk=None):
        connector = self._get_connector(pk)
        form = ConnectorForm(instance=connector)
        return render(request, self.template_name, {"object": connector, "form": form})
    def post(self, request, pk=None):
        connector = self._get_connector(pk)
        if "save_connector" in request.POST:
            previous_url = (connector.url or "").strip() if connector else ""
            form = ConnectorForm(request.POST, instance=connector)
            if form.is_valid():
                obj = form.save(commit=False)
                if not connector:
                    obj.owner = request.user
                webhook_url = (obj.url or "").strip()
                if connector and webhook_url != previous_url:
                    failed_bots = []
                    for bot in obj.chatbots.filter(bot_id__gt=0).select_related("app_instance"):
                        try:
                            _update_registered_bot(bot, {
                                "eventMode": "webhook",
                                "webhookUrl": webhook_url,
                            })
                        except Exception:
                            failed_bots.append(str(bot.id))
                    if failed_bots:
                        form.add_error("url", _("Failed to update bots in Bitrix24: %(ids)s") % {
                            "ids": ", ".join(failed_bots),
                        })
                        return render(request, self.template_name, {"object": connector, "form": form})
                obj.save()
                messages.success(request, _("Connector saved."))
                return redirect("connector_list")
            messages.error(request, _("Please fix form errors."))
            return render(request, self.template_name, {"object": connector, "form": form})
        if "delete_connector" in request.POST and connector:
            if connector.owner_id != request.user.id:
                messages.error(request, _("Only the connector owner can delete it."))
                return redirect("connector_edit", pk=connector.pk)
            connector.delete()
            messages.success(request, _("Connector deleted."))
            return redirect("connector_list")
        return redirect("connector_list")

class BotEditView(LoginRequiredMixin, View):
    template_name = "bitbot/edit.html"
    def _get_bot(self, pk):
        if not pk:
            return None
        
        user = self.request.user
        admin_portal_ids = BitrixUser.objects.filter(owner=user, admin=True, active=True).values_list('bitrix_id', flat=True)

        qs = ChatBot.objects.filter(
            Q(owner=user) | Q(app_instance__portal__id__in=admin_portal_ids)
        ).select_related("connector", "app_instance")
        
        return get_object_or_404(qs, pk=pk)

    def get(self, request, pk=None):
        bot = self._get_bot(pk)
        form = ChatBotForm(instance=bot, user=request.user)
        ctx = {
            "object": bot,
            "form": form,
            "commands": bot.commands.all().prefetch_related("langs") if bot else [],
            "cmd_form": CommandCreateForm(),
            "lang_formset": CommandLangFormSet(prefix="lang"),
        }
        return render(request, self.template_name, ctx)

    @transaction.atomic
    def post(self, request, pk=None):
        bot = self._get_bot(pk)

        # Сохранение/обновление бота
        if "save_bot" in request.POST:
            form = ChatBotForm(request.POST, instance=bot, user=request.user)
            if form.is_valid():
                bot = form.save(commit=False)
                if not bot.owner:
                    bot.owner = request.user
                webhook_url = (bot.connector.url or "").strip()
                if not webhook_url:
                    messages.error(request, _("Connector URL is required for bot events."))
                    return self.get(request, pk=bot.pk)
                if bot.bot_id:
                    try:
                        _update_registered_bot(bot, {
                            "eventMode": "webhook",
                            "webhookUrl": webhook_url,
                            "isSupportOpenline": bot.bot_type == "openline",
                            "properties": {"name": bot.name},
                        })
                    except Exception:
                        messages.error(request, _("Failed to update bot in Bitrix24."))
                        return self.get(request, pk=bot.pk)
                    bot.save()
                else:
                    bot.save()
                    payload = {
                        "fields": {
                            "code": f"bitbot_{bot.id}",
                            "type": bot.bot_type,
                            "eventMode": "webhook",
                            "webhookUrl": webhook_url,
                            "isSupportOpenline": bot.bot_type == "openline",
                            "properties": {
                                "name": bot.name,
                            },
                        },
                    }
                    try:
                        resp = call_method(bot.app_instance, "imbot.v2.Bot.register", payload)
                        bot.bot_id = resp.get("result", {}).get("bot", {}).get("id", 0)
                        bot.save()
                    except Exception as e:
                        messages.error(request, e)
                
                if not bot.date_end and "separator.home" in settings.INSTALLED_APPS:
                    from separator.home.utils import get_trial
                    bot.date_end = get_trial(bot.owner, "bitbot")
                    bot.save()

                messages.success(request, _("Bot saved."))
                return redirect(reverse("bitbot_edit", kwargs={"pk": bot.pk}))
            messages.error(request, _("Please fix bot form errors."))
            return self.get(request, pk=bot.pk if bot else None)

        # Добавление команды
        if "add_command" in request.POST:
            if not bot:
                messages.error(request, _("Save the bot first."))
                return redirect("bitbot_add")
            if not bot.bot_id:
                messages.error(request, _("Register the bot in Bitrix24 first."))
                return redirect(reverse("bitbot_edit", kwargs={"pk": bot.pk}))
            cmd_form = CommandCreateForm(request.POST)
            lang_formset = CommandLangFormSet(request.POST, prefix="lang")
            if cmd_form.is_valid() and lang_formset.is_valid():
                valid_translations = []
                for f in lang_formset:
                    cd = f.cleaned_data or {}
                    if cd.get('DELETE'):
                        continue
                    lang = (cd.get("language") or "").strip()
                    title = (cd.get("title") or "").strip()
                    if lang and title:
                        valid_translations.append(cd)
                if not valid_translations:
                    messages.error(request, _("Add at least one translation (language and title)."))
                    return self.get(request, pk=bot.pk)

                cmd = cmd_form.save(commit=False)
                cmd.bot = bot

                # Регистрация команды в Bitrix:
                title = {}
                params = {}
                for cd in valid_translations:
                    language = cd["language"].strip()
                    title[language] = cd["title"].strip()
                    command_params = (cd.get("params") or "").strip()
                    if command_params:
                        params[language] = command_params

                payload = {
                    "botId": bot.bot_id,
                    "fields": {
                        "command": cmd.command,
                        "common": bitrix_bool(cmd.common),
                        "hidden": bitrix_bool(cmd.hidden),
                        "extranetSupport": bitrix_bool(cmd.extranet),
                        "title": title,
                        "params": params,
                    },
                }
                try:
                    resp = call_method(bot.app_instance, "imbot.v2.Command.register", payload)
                    cmd.command_id = int(resp["result"]["command"]["id"])
                    if not cmd.command_id:
                        raise ValueError("Bitrix24 did not confirm the command registration")
                    with transaction.atomic():
                        cmd.save()
                        CommandLang.objects.bulk_create([
                            CommandLang(
                                command=cmd,
                                language=cd["language"].strip(),
                                title=cd["title"].strip(),
                                params=(cd.get("params") or "").strip() or None,
                            ) for cd in valid_translations
                        ])
                    messages.success(request, _("Command added."))
                    return redirect(reverse("bitbot_edit", kwargs={"pk": bot.pk}))
                except Exception as e:
                    messages.error(request, e)
                    return self.get(request, pk=bot.pk)
            messages.error(request, _("Please fix command form/translations."))
            return self.get(request, pk=bot.pk)

        # Удаление команды
        if "delete_command" in request.POST and bot:
            cmd_id = request.POST.get("command_id")
            cmd = Command.objects.filter(id=cmd_id, bot=bot).first()
            if not cmd:
                messages.error(request, _("Command not found."))
                return redirect(reverse("bitbot_edit", kwargs={"pk": bot.pk}))

            # Удаление команды на портале Bitrix:
            if cmd.command_id:
                try:
                    resp = call_method(bot.app_instance, "imbot.v2.Command.unregister", {
                        "botId": bot.bot_id,
                        "commandId": cmd.command_id,
                    })
                    cmd.delete()
                    messages.success(request, resp)
                except Exception as e:
                    messages.error(request, e)
            else:
                cmd.delete()
                messages.success(request, _("Command deleted."))
            return redirect(reverse("bitbot_edit", kwargs={"pk": bot.pk}))

        # Удаление бота (опционально, если добавите кнопку)
        if "delete_bot" in request.POST and bot:
            if bot.bot_id:
                try:
                    resp = call_method(bot.app_instance, "imbot.v2.Bot.unregister", {"botId": bot.bot_id})
                    bot.delete()
                    messages.success(request, resp)
                except Exception as e:
                    messages.error(request, e)
            return redirect("bitbot_list")

        return redirect("bitbot_list")
