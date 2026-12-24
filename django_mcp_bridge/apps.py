from urllib.parse import urlsplit

from django.apps import AppConfig
from django.core.checks import Error, Tags, register
from django.core.exceptions import ImproperlyConfigured

from .conf import admin_site, admin_theme, option, provider_timeout


class DjangoMCPBridgeConfig(AppConfig):
    name = "django_mcp_bridge"
    # Retain the stored migration, model and permission identity.
    label = "django_daisy_mcp"
    verbose_name = "Django MCP Bridge"
    default_auto_field = "django.db.models.BigAutoField"
    icon = "fa-solid fa-wand-magic-sparkles"
    divider_title = "AI Tools"
    priority = -1

    def ready(self):
        register(Tags.security)(check_settings)
        if option("UI_ENABLED"):
            from .admin import ChatSkillAdmin, ChatModelAdmin
            from .models import ChatSkill, ChatModel

            site = admin_site()
            if not site.is_registered(ChatModel):
                site.register(ChatModel, ChatModelAdmin)
            if not site.is_registered(ChatSkill):
                site.register(ChatSkill, ChatSkillAdmin)


def check_settings(app_configs, **kwargs):
    from .service import project_tools, validate_schema
    from .tools import ToolDispatcher
    from jsonschema import Draft202012Validator, SchemaError

    errors = []

    def names(value):
        return isinstance(value, (list, tuple, set, frozenset)) and all(isinstance(item, str) and item for item in value)

    for key in ("ALLOWED_MODELS", "WRITE_OPERATIONS", "EXCLUDED_MODELS", "APPROVAL_REQUIRED_OPERATIONS"):
        value = option(key)
        if value is None and key in ("ALLOWED_MODELS", "WRITE_OPERATIONS"):
            continue
        if not names(value):
            errors.append(Error(f"{key} must contain a sequence of names.", id="django_mcp_bridge.E008"))
    for key in ("ALLOWED_FIELDS", "REVIEW_FIELDS", "EXCLUDED_FIELDS"):
        value = option(key)
        if not isinstance(value, dict) or any(not isinstance(k, str) or not names(v) for k, v in value.items()):
            errors.append(Error(f"{key} must map model labels to field names.", id="django_mcp_bridge.E009"))
    if option("MCP_ENABLED"):
        path = option("MCP_PATH")
        public = urlsplit(option("MCP_PUBLIC_URL"))
        if not isinstance(path, str) or not path.startswith("/") or path in {"/", "/admin"} or path.endswith("/") or "?" in path or "#" in path:
            errors.append(Error("Use a dedicated MCP path without trailing slash.", id="django_mcp_bridge.E001"))
        if option("MCP_PUBLIC_URL") and (public.scheme != "https" or not public.hostname or public.path != path
                                         or public.username or public.password or public.query or public.fragment):
            errors.append(Error("MCP_PUBLIC_URL must be an HTTPS URL with the configured path.", id="django_mcp_bridge.E002"))
    if option("CHAT_WRITES_ENABLED") and not option("WRITES_ENABLED"):
        errors.append(Error("Chat writes require WRITES_ENABLED.", id="django_mcp_bridge.E003"))
    for key in ("USER_REQUESTS_PER_MINUTE", "TOKEN_REQUESTS_PER_MINUTE", "MAX_CONCURRENT_TOOLS",
                "MAX_CONCURRENT_CHATS", "LEASE_SECONDS", "REPORT_MAX_QUERIES", "REPORT_TIMEOUT_SECONDS",
                "CHAT_TOKEN_LIMIT", "CHAT_SPEND_LIMIT_MICROS", "CHAT_TOKEN_PRICE_MICROS",
                "CHAT_PROMPT_OVERHEAD", "CHAT_MAX_COMPLETION_TOKENS"):
        value = option(key)
        if value is None and key not in {"LEASE_SECONDS", "CHAT_PROMPT_OVERHEAD", "CHAT_MAX_COMPLETION_TOKENS"}:
            continue
        if type(value) is not int or value <= 0:
            errors.append(Error(f"{key} must be a positive integer.", id="django_mcp_bridge.E005"))
    for name in ("ENFORCE_PERSONAL_BUDGET", "CHAT_REQUIRE_TOOL_RESULT"):
        if type(option(name)) is not bool:
            errors.append(Error(f"{name} must be boolean.", id="django_mcp_bridge.E010"))
    if option("CHAT_SPEND_LIMIT_MICROS") and not option("CHAT_TOKEN_PRICE_MICROS"):
        errors.append(Error("Configure CHAT_TOKEN_PRICE_MICROS for spend limits.", id="django_mcp_bridge.E006"))
    try:
        admin_theme()
        provider_timeout()
        tools = project_tools()
        ToolDispatcher(tools, schema_validator=validate_schema)
        for tool in tools:
            Draft202012Validator.check_schema(tool.input_schema)
            if tool.output_schema is not None:
                Draft202012Validator.check_schema(tool.output_schema)
    except (ImproperlyConfigured, SchemaError, ImportError, TypeError, AttributeError, ValueError) as exc:
        errors.append(Error("Invalid Django MCP Bridge provider or project tools configuration.",
                            hint=str(exc) if isinstance(exc, ImproperlyConfigured) else None,
                            id="django_mcp_bridge.E004"))
    return errors
