import os

from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "examples.shop.settings")
django_application = get_asgi_application()

from django_mcp_bridge.asgi import mount_mcp

application = mount_mcp(ASGIStaticFilesHandler(django_application))
