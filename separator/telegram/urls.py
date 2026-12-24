from django.urls import path

from .views import telegram_bot, telegram_bots

urlpatterns = [
    path("", telegram_bots, name="telegram-bots"),
    path("<int:bot_id>/", telegram_bot, name="telegram-bot"),
]

