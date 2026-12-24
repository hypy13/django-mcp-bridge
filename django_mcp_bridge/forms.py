import re
from urllib.parse import urlsplit

from django import forms
from django.contrib.admin.widgets import RelatedFieldWidgetWrapper
from django.core.exceptions import ImproperlyConfigured
from django.utils.encoding import iri_to_uri
from django.utils.translation import gettext_lazy as _

from .conf import option, provider_base_endpoint
from .provider import is_public_address
from .models import ChatModel


class ChatModelSelect(RelatedFieldWidgetWrapper):
    template_name = "django_mcp_bridge/chat_model_widget.html"


class ChatModelSelectionForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        budget = self.fields["token_budget"]
        if option("ENFORCE_PERSONAL_BUDGET"):
            budget.required = True
            budget.help_text = _("Required. Chat reserves tokens before each provider request.")
        if option("CHAT_TOKEN_LIMIT"):
            budget.help_text += _(" The project also limits provider use to %(limit)s tokens per user.") % {
                "limit": option("CHAT_TOKEN_LIMIT"),
            }
        if option("CHAT_SPEND_LIMIT_MICROS"):
            budget.help_text += _(" The project also enforces a spending limit.")

    selected_model = forms.ModelChoiceField(
        label=_("Shared chat model"),
        queryset=ChatModel.objects.order_by("name", "pk"),
        required=False,
        empty_label=_("Select a chat model"),
        widget=forms.Select(attrs={"class": "select select-sm w-full"}),
    )
    token_budget = forms.IntegerField(
        label=_("Token budget"), min_value=1, max_value=10**12, required=False,
        widget=forms.NumberInput(attrs={"class": "input input-sm", "inputmode": "numeric"}),
        help_text=_("Optional. Sets the scale of the usage bar. Chat can continue past this budget."),
    )


class ChatPreferencesForm(ChatModelSelectionForm):
    base_url = forms.URLField(
        label=_("Provider base URL"), max_length=2048, required=False, assume_scheme="https",
        widget=forms.URLInput(attrs={"class": "input input-sm", "placeholder": "https://api.example.com/v1"}),
    )
    model = forms.CharField(
        label=_("Chat model"), max_length=255, required=False,
        widget=forms.TextInput(attrs={"class": "input input-sm", "spellcheck": "false"}),
    )
    api_key = forms.CharField(
        label=_("Provider API token"), max_length=4096, required=False,
        widget=forms.PasswordInput(attrs={"class": "input input-sm", "autocomplete": "new-password"}),
    )

    def clean_base_url(self):
        base_url = self.cleaned_data["base_url"].rstrip("/")
        if not base_url:
            return ""
        parsed = urlsplit(base_url)
        try:
            provider_base_endpoint(base_url, allow_local=False)
        except ImproperlyConfigured:
            raise forms.ValidationError(_("Enter an HTTPS base URL without credentials, a query, or a fragment.")) from None
        if any(char in base_url for char in "?#"):
            raise forms.ValidationError(_("Enter a valid HTTPS base URL without a query or fragment."))
        if not parsed.hostname.isascii():
            raise forms.ValidationError(_("Enter the provider hostname in ASCII or punycode."))
        try:
            public_host = is_public_address(parsed.hostname)
        except ValueError:
            hostname = parsed.hostname.rstrip(".")
            public_host = "." in hostname and not hostname.endswith(".localhost")
        if not public_host:
            raise forms.ValidationError(_("Enter a public HTTPS provider address."))
        base_url = iri_to_uri(base_url.removesuffix("/chat/completions"))
        if len(base_url) > self.fields["base_url"].max_length:
            raise forms.ValidationError(_("The encoded provider URL is too long."))
        return base_url

    def clean_api_key(self):
        api_key = self.cleaned_data["api_key"]
        if api_key and not re.fullmatch(r"[\x21-\x7e]+", api_key):
            raise forms.ValidationError(_("Enter an API token without spaces or control characters."))
        return api_key

    def clean_extra_params(self):
        value = self.cleaned_data.get("extra_params")
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise forms.ValidationError(_("Enter a JSON object of key/value request parameters."))
        blocked = sorted(self.RESERVED_EXTRA_PARAMS.intersection(value))
        if blocked:
            raise forms.ValidationError(
                _("Reserved request keys cannot be overridden: %(keys)s.") % {"keys": ", ".join(blocked)}
            )
        return value

    def clean(self):
        return super().clean()


class ChatModelForm(ChatPreferencesForm, forms.ModelForm):
    RESERVED_EXTRA_PARAMS = frozenset({"model", "messages", "stream", "stream_options", "tools", "tool_choice"})

    name = forms.CharField(
        label=_("Display name"), max_length=255,
        widget=forms.TextInput(attrs={"class": "input input-sm", "placeholder": "e.g. Production LLM"}),
    )
    extra_params = forms.JSONField(
        label=_("Extra request parameters"),
        required=False,
        initial=dict,
        help_text=_('Optional JSON object merged into chat completion requests (e.g. {"reasoning_effort": "none"}).'),
        widget=forms.Textarea(attrs={
            "class": "input input-sm", "rows": 2, "spellcheck": "false",
            "placeholder": '{"reasoning_effort": "none"}',
        }),
    )

    class Meta:
        model = ChatModel
        fields = ("name", "model", "base_url", "extra_params")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in ("selected_model", "token_budget"):
            self.fields.pop(field, None)
        self.fields["model"].required = True
        self.fields["base_url"].required = True
        self.fields["api_key"].required = not self.instance.pk

    def clean_extra_params(self):
        value = self.cleaned_data.get("extra_params")
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise forms.ValidationError(_("Enter a JSON object of key/value request parameters."))
        blocked = sorted(self.RESERVED_EXTRA_PARAMS.intersection(value))
        if blocked:
            raise forms.ValidationError(
                _("Reserved request keys cannot be overridden: %(keys)s.") % {"keys": ", ".join(blocked)}
            )
        return value

    def clean(self):
        data = super().clean()
        if self.instance.pk and data.get("base_url") != self.instance.base_url and not data.get("api_key"):
            self.add_error("api_key", _("Enter an API token for this provider URL."))
        return data
