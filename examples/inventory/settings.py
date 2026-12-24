"""Separate loopback-only example of a single reviewed write operation."""
from examples.shop.settings import *  # noqa: F403

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": Path(__file__).with_name("demo.sqlite3")}}
MCP_BRIDGE = {
    **MCP_BRIDGE,
    "ALLOWED_MODELS": ["shop.product"],
    "PROJECT_TOOLS": ["examples.shop.tools.reorder", "examples.inventory.tools.receive"],
    "WRITES_ENABLED": True,
    "WRITE_OPERATIONS": ["stock_receive"],
    "APPROVAL_REQUIRED_OPERATIONS": ["stock_receive"],
}
