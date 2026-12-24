from django.urls import re_path

from .consumers import SoftphoneConsumer

websocket_urlpatterns = [
    re_path(r"ws/waba/phone/$", SoftphoneConsumer.as_asgi()),
]
