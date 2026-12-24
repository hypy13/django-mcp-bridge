from urllib.parse import urlsplit

from django.apps import apps
from django.conf import settings
from django.contrib import admin
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string


DEFAULTS = {
    "UI_ENABLED": False,
    "MCP_ENABLED": False,
    "WRITES_ENABLED": False,
    "WRITE_OPERATIONS": None,
    "APPROVAL_REQUIRED_OPERATIONS": (),
    "CHAT_WRITES_ENABLED": False,
    "MCP_PATH": "/mcp",
    "MCP_PUBLIC_URL": "",
    "MCP_ALLOWED_ORIGINS": (),
    "ADMIN_SITE": None,
    "ADMIN_THEME": None,
    "ACCESS_PERMISSION": None,
    "PREPARE_AGENT_REQUEST": None,
    "ALLOWED_MODELS": None,
    "ALLOWED_FIELDS": {},
    "REVIEW_FIELDS": {},
    "EXCLUDED_MODELS": (),
    "EXCLUDED_FIELDS": {},
    "ENABLED_ACTIONS": (),
    "PROJECT_TOOLS": (),
    "CHAT_DIRECT_RESULT_TOOLS": (),
    "CHAT_DIRECT_BUILTIN_TOOLS": True,
    "CHAT_TOOL_PIPELINE": True,
    "CHAT_REQUIRE_TOOL_RESULT": False,
    "CHAT_PROVIDER_TIMEOUT": 60,
    "USER_REQUESTS_PER_MINUTE": None,
    "TOKEN_REQUESTS_PER_MINUTE": None,
    "MAX_CONCURRENT_TOOLS": None,
    "MAX_CONCURRENT_CHATS": None,
    "LEASE_SECONDS": 600,
    "REPORT_MAX_QUERIES": None,
    "REPORT_TIMEOUT_SECONDS": None,
    "CHAT_TOKEN_LIMIT": None,
    "CHAT_SPEND_LIMIT_MICROS": None,
    "CHAT_TOKEN_PRICE_MICROS": None,
    "ENFORCE_PERSONAL_BUDGET": False,
    "CHAT_PROMPT_OVERHEAD": 1024,
    "CHAT_MAX_COMPLETION_TOKENS": 2048,
    "TOKEN_DAYS": 30,
    "HISTORY_DAYS": 30,
    "AUDIT_DAYS": 90,
}


def option(name):
    options = getattr(settings, "MCP_BRIDGE", {})
    return options.get(name, DEFAULTS[name])


ADMIN_THEMES = ("daisy", "unfold", "django")


def admin_theme():
    """Return the active admin theme identifier ('daisy', 'unfold', or 'django')."""
    configured = option("ADMIN_THEME")
    if configured is not None:
        if configured not in ADMIN_THEMES:
            raise ImproperlyConfigured(
                f"ADMIN_THEME must be one of {', '.join(ADMIN_THEMES)}."
            )
        return configured
    if apps.is_installed("django_daisy"):
        return "daisy"
    if apps.is_installed("unfold"):
        return "unfold"
    return "django"


def admin_site():
    dotted = option("ADMIN_SITE")
    return import_string(dotted) if dotted else admin.site


def can_access(request, site=None):
    return (
        (site or admin_site()).has_permission(request)
        and (not option("ACCESS_PERMISSION") or request.user.has_perm(option("ACCESS_PERMISSION")))
    )


def provider_timeout() -> int:
    timeout = option("CHAT_PROVIDER_TIMEOUT")
    if type(timeout) is not int or timeout <= 0:
        raise ImproperlyConfigured("CHAT_PROVIDER_TIMEOUT must be a positive integer in seconds.")
    return timeout


def provider_endpoint(config):
    if not config or not all(config.get(key) for key in ("BASE_URL", "MODEL", "API_KEY")):
        raise ImproperlyConfigured("Select a chat model in chat settings.")
    return provider_base_endpoint(config["BASE_URL"], allow_local=False)


def provider_base_endpoint(base, *, allow_local=True):
    try:
        parsed = urlsplit(base)
        port = parsed.port
    except ValueError as exc:
        raise ImproperlyConfigured("Chat provider BASE_URL is invalid.") from exc
    if (
        not parsed.hostname or port == 0 or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment
        or (parsed.scheme != "https" and not (
            allow_local and settings.DEBUG and parsed.scheme == "http"
            and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        ))
    ):
        raise ImproperlyConfigured("Chat provider BASE_URL requires HTTPS or a local development URL.")
    return base.rstrip("/") + "/chat/completions"
