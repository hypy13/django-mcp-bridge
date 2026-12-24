from django import forms
from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from .conf import admin_theme, can_access
from .forms import ChatModelForm
from .models import ChatModel, ChatPreferences, ChatSkill
from .preferences import encrypt_api_key
from .skills import MAX_SKILL_BYTES, SKILL_NAME


def _base_model_admin():
    if admin_theme() == "unfold":
        try:
            from unfold.admin import ModelAdmin as UnfoldModelAdmin
            return UnfoldModelAdmin
        except ImportError:
            pass
    return admin.ModelAdmin


BaseModelAdmin = _base_model_admin()


class ChatSkillForm(forms.ModelForm):
    name = forms.RegexField(
        regex=SKILL_NAME,
        max_length=64,
        help_text=_("Use lowercase letters, digits, and single hyphens."),
        error_messages={"invalid": _("Use lowercase letters, digits, and single hyphens.")},
    )

    class Meta:
        model = ChatSkill
        fields = ("name", "description", "load_mode", "instructions")
        help_texts = {
            "description": _("Explain when the chat model should use this skill."),
            "load_mode": _(
                "Load by default lets the chat model discover this skill automatically; "
                "Explicit /command only loads it when an admin invokes /skill-name in chat."
            ),
            "instructions": _("Enter the workflow in Markdown."),
        }

    def clean_instructions(self):
        instructions = self.cleaned_data["instructions"]
        if len(instructions.encode("utf-8")) > MAX_SKILL_BYTES:
            raise forms.ValidationError(_("Skill instructions are limited to 64 KiB."))
        return instructions


class ChatSkillAdmin(BaseModelAdmin):
    form = ChatSkillForm
    list_display = ("name", "load_mode", "description")
    list_filter = ("load_mode",)
    search_fields = ("name", "description")
    ordering = ("name",)

    def get_readonly_fields(self, request, obj=None):
        return ("name",) if obj is not None else ()

    def save_model(self, request, obj, form, change):
        # An add must not overwrite a skill with the same primary key.
        obj.save(force_insert=not change)


class ChatModelAdmin(BaseModelAdmin):
    form = ChatModelForm
    list_display = ("name", "model", "base_url", "creator")
    fields = ("name", "model", "base_url", "api_key", "extra_params")

    def has_module_permission(self, request):
        return can_access(request)

    def has_view_permission(self, request, obj=None):
        return can_access(request) and (obj is None or request.user.is_superuser or obj.creator_id == request.user.pk)

    def has_add_permission(self, request):
        return can_access(request)

    def has_change_permission(self, request, obj=None):
        return can_access(request) and (obj is None or request.user.is_superuser or obj.creator_id == request.user.pk)

    def has_delete_permission(self, request, obj=None):
        return self.has_change_permission(request, obj)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs if request.user.is_superuser else qs.filter(creator=request.user)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.creator = request.user
        if form.cleaned_data.get("api_key"):
            obj.encrypted_api_key = encrypt_api_key("shared", form.cleaned_data["api_key"])
        obj.save()
        if not change and request.GET.get("_popup") == "1" and request.GET.get("activate_for_chat") == "1":
            ChatPreferences.objects.update_or_create(user=request.user, defaults={"selected_model": obj})
