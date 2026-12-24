"""Linking Telegram for sign-in, under accounts/telegram/ (config/urls.py); the code page is users messenger-login."""

from django.urls import path

from .views import telegram_link, telegram_unlink

urlpatterns = [
    path("link/", telegram_link, name="telegram-link"),
    path("unlink/", telegram_unlink, name="telegram-unlink"),
]
