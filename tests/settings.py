import os

SECRET_KEY = "testing-only"
DEBUG = True
ALLOWED_HOSTS = ["testserver"]
ROOT_URLCONF = "tests.urls"
STATIC_URL = "/static/"
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "django_mcp_bridge",
]
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]
DAISY_SETTINGS = {"ADMIN_LINKS": ["django_mcp_bridge.views.navigation_link"]}
MCP_BRIDGE = {
    "UI_ENABLED": True,
    "MCP_ENABLED": True,
    "WRITES_ENABLED": True,
    "PROJECT_TOOLS": ("tests.project.site_tool", "tests.project.project_write"),
}


if socket := os.environ.get("MCP_BRIDGE_TEST_POSTGRES_SOCKET"):
    DATABASES["default"] = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "postgres",
        "HOST": socket,
        "USER": os.environ.get("MCP_TEST_DB_USER", ""),
        "PASSWORD": os.environ.get("MCP_TEST_DB_PASSWORD", ""),
        "PORT": os.environ.get("MCP_BRIDGE_TEST_POSTGRES_PORT", "5432"),
    }
