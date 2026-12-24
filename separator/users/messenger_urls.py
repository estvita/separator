"""Sign-in with a messenger code, under accounts/messenger/ (config/urls.py, separator.users.messenger_login)."""

from django.urls import path

from .views import messenger_login_view, messenger_verify_view

urlpatterns = [
    path("", messenger_login_view, name="messenger-login"),
    path("verify/", messenger_verify_view, name="messenger-verify"),
]
