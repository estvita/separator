from django.http import HttpResponse
from rest_framework.permissions import AllowAny
from rest_framework.viewsets import GenericViewSet

from separator.telegram.tasks import process_update


class TelegramWebhook(GenericViewSet):
    """Updates of all connected bots; the bot is identified by X-Telegram-Bot-Api-Secret-Token."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def create(self, request, *args, **kwargs):
        secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if not secret:
            return HttpResponse(status=403)
        process_update.delay(secret, request.data)
        return HttpResponse("ok")
