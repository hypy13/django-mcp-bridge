import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "examples.inventory.settings")

from examples.shop.asgi import application

__all__ = ["application"]
