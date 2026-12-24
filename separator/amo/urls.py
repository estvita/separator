from django.urls import path

from . import views

app_name = "amo"

urlpatterns = [
    path("", views.installations, name="installations"),
    path("<uuid:installation_id>/", views.account_detail, name="account"),
    path("connect/", views.connect, name="connect"),
    path("channel/<int:knot_id>/", views.channel_chat, name="channel-chat"),
    path("confirm/", views.confirm, name="confirm"),
    path("login/", views.amo_login, name="login"),
    path("widget/session/", views.widget_session, name="widget-session"),
    path("widget/connect/", views.widget_connect, name="widget-connect"),
    path("widget/linked/", views.widget_linked, name="widget-linked"),
    path("oauth/<slug:code>/", views.oauth, name="oauth"),
    path("widget/ticket/", views.widget_ticket, name="widget-ticket"),
    path("calls/<uuid:call_id>/recording/", views.recording_upload, name="recording-upload"),
]
