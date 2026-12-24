import base64

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext as _

from .models import ChatModel, ChatPreferences


def _key_cipher(user_id, purpose="provider_api_key"):
    return MultiFernet([
        Fernet(base64.urlsafe_b64encode(salted_hmac(
            f"django_daisy_mcp.{purpose}", str(user_id), secret=secret, algorithm="sha256",
        ).digest()))
        for secret in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS)
    ])


def encrypt_api_key(user_id, api_key):
    return _key_cipher(user_id).encrypt(api_key.encode("ascii"))


@transaction.atomic
def save_chat_preferences(user, data):
    preferences, _created = ChatPreferences.objects.select_for_update().get_or_create(user=user)
    preferences.selected_model = data.get("selected_model")
    if preferences.selected_model_id or "base_url" not in data:
        preferences.token_budget = data["token_budget"]
        preferences.save(update_fields=["selected_model", "token_budget"])
        return
    base_url = data["base_url"]
    endpoint_changed = base_url != preferences.base_url
    api_key = data["api_key"]
    if base_url and not api_key and (endpoint_changed or not preferences.encrypted_api_key):
        raise ValidationError(_("Enter an API token for this provider URL."))
    if api_key:
        preferences.encrypted_api_key = encrypt_api_key(user.pk, api_key)
    elif endpoint_changed:
        preferences.encrypted_api_key = b""
    preferences.base_url = base_url
    preferences.model = data["model"]
    preferences.token_budget = data["token_budget"]
    preferences.save(update_fields=["selected_model", "base_url", "model", "token_budget", "encrypted_api_key"])


def default_chat_model():
    return ChatModel.objects.order_by("name", "pk").first()


def _shared_model_config(selected):
    try:
        key = _key_cipher("shared").decrypt(bytes(selected.encrypted_api_key)).decode("ascii")
    except InvalidToken:
        raise ImproperlyConfigured("Update the shared model API token.") from None
    return {
        "BASE_URL": selected.base_url,
        "MODEL": selected.model,
        "API_KEY": key,
        "EXTRA_PARAMS": selected.extra_params or {},
    }


def chat_config(preferences):
    config = {}
    if preferences is not None:
        if preferences.selected_model_id:
            return _shared_model_config(preferences.selected_model)
        if preferences.base_url:
            config.update(BASE_URL=preferences.base_url, API_KEY="")
            if preferences.model:
                config["MODEL"] = preferences.model
            if preferences.encrypted_api_key:
                try:
                    config["API_KEY"] = _key_cipher(preferences.user_id).decrypt(
                        bytes(preferences.encrypted_api_key),
                    ).decode("ascii")
                except InvalidToken:
                    raise ImproperlyConfigured("Enter your provider API token again in chat settings.") from None
            return config
    if (selected := default_chat_model()) is not None:
        return _shared_model_config(selected)
    return config


def token_usage(preferences):
    used = preferences.tokens_used if preferences is not None else 0
    budget = preferences.token_budget if preferences is not None else None
    return {
        "used": used,
        "budget": budget,
        "remaining": max(0, budget - used) if budget is not None else None,
    }
