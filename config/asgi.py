# asgi.py
import os
from django.conf import settings
from django.core.asgi import get_asgi_application
from channels.routing import ProtocolTypeRouter, URLRouter

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.production")
django_asgi_app = get_asgi_application()

import separator.asterx.routing
import separator.waba.routing

http_app = django_asgi_app
if "separator.home" in settings.INSTALLED_APPS:
    from separator.home.mcp import a2a

    http_app = a2a.with_agent(django_asgi_app)

application = ProtocolTypeRouter({
    "http": http_app,
    "websocket": URLRouter(
        separator.asterx.routing.websocket_urlpatterns
        + separator.waba.routing.websocket_urlpatterns
    ),
})
