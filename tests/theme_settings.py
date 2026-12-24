from .settings import *  # noqa: F403

theme = os.environ["MCP_TEST_THEME"]
INSTALLED_APPS.insert(0, theme)
DAISY_SETTINGS = {"ADMIN_LINKS": ["django_mcp_bridge.views.navigation_link"]}
