from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from django_mcp_bridge.models import ChatModel
from django_mcp_bridge.conf import admin_theme


class ThemeTests(TestCase):
    def test_admin_pages_and_shared_app_identity(self):
        self.assertEqual(ChatModel._meta.app_label, "django_daisy_mcp")
        self.client.force_login(get_user_model().objects.create_superuser(username="operator"))
        response = self.client.get(reverse("django_mcp_bridge:index"))
        self.assertContains(response, f'data-admin-theme="{admin_theme()}"')
        for model in ("chatmodel", "chatskill"):
            response = self.client.get(reverse(f"admin:django_daisy_mcp_{model}_changelist"))
            self.assertEqual(response.status_code, 200)
