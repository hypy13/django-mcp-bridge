import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.message import Message as HTTPHeaders
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import json
import socket
from unittest import skipUnless
from unittest.mock import patch
from urllib.error import HTTPError

from asgiref.testing import ApplicationCommunicator
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.management import call_command, CommandError
from django.core.asgi import get_asgi_application
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone
from httpx2 import ASGITransport, AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from django_mcp_bridge.tools import ToolError
from django_mcp_bridge.asgi import mount_mcp
from django_mcp_bridge.models import AgentToken, ChatModel, ChatPreferences, ChatSkill, Conversation, TemporaryUpload
from django_mcp_bridge.preferences import encrypt_api_key
from django_mcp_bridge.provider import PublicHTTPSConnection
from django_mcp_bridge.service import issue_token, tool_call

INDEX = "/admin/mcp/"
CHAT = INDEX + "chat/"
UPLOAD = INDEX + "agent/upload/"
DEFAULT_SKILL_NAMES = ["chart-data", "review-record-history", "summarize-records"]


def completion_stream(*events, finished=True):
    data = b"".join(f"data: {json.dumps(event)}\n\n".encode() for event in events)
    response = BytesIO(data + (b"data: [DONE]\n\n" if finished else b""))
    response.headers = HTTPHeaders()
    response.headers["Content-Type"] = "text/event-stream"
    return response


def completion_delta(delta, finish_reason=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}


class ChatSetup:
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username="operator", password="test", email="")
        self.default_model = ChatModel.objects.create(
            name="Default test model", model="test", base_url="https://provider.example/v1",
            encrypted_api_key=encrypt_api_key("shared", "test"), creator=self.user,
        )
        ChatPreferences.objects.create(user=self.user, selected_model=self.default_model)
        self.client.force_login(self.user)


@override_settings(DEBUG=True)
class AdminPluginTests(ChatSetup, TestCase):
    @skipUnless(apps.is_installed("django_daisy"), "Requires django_daisy sidebar integration.")
    def test_chat_and_skills_share_a_sidebar_group(self):
        response = self.client.get(INDEX)
        self.assertEqual(response.status_code, 200)
        sidebar = response.context["daisy_sidebar_entries"]
        skills_url = reverse("admin:django_daisy_mcp_chatskill_changelist")
        group = next(entry for entry in sidebar if entry.get("app_label") == "django_daisy_mcp")
        self.assertTrue(group["link_active"])
        self.assertEqual(
            [model["admin_url"] for model in group["models"]],
            [INDEX, reverse("admin:django_daisy_mcp_chatmodel_changelist"), skills_url],
        )
        self.assertFalse(any(entry.get("url") == INDEX for entry in sidebar))

        staff = get_user_model().objects.create_user(username="chat-only", is_staff=True)
        self.client.force_login(staff)
        response = self.client.get(INDEX)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{INDEX}"')
        self.assertNotContains(response, f'href="{skills_url}"')

    def test_admin_theme_detection_and_override(self):
        from django_mcp_bridge.apps import check_settings
        from django_mcp_bridge.conf import admin_theme

        self.assertEqual(admin_theme(), "django")
        response = self.client.get(INDEX)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-admin-theme="django"')
        self.assertContains(response, '<div class="breadcrumbs">')

        with patch("django_mcp_bridge.conf.apps.is_installed", side_effect=lambda app: app == "unfold"):
            self.assertEqual(admin_theme(), "unfold")
        with patch("django_mcp_bridge.conf.apps.is_installed", side_effect=lambda app: app == "django_daisy"):
            self.assertEqual(admin_theme(), "daisy")

        with override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "ADMIN_THEME": "unfold"}):
            self.assertEqual(admin_theme(), "unfold")
            self.assertContains(self.client.get(INDEX), 'data-admin-theme="unfold"')
            self.assertEqual(check_settings(None), [])

        with override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "ADMIN_THEME": "unknown"}):
            errors = check_settings(None)
            self.assertEqual([error.id for error in errors], ["django_mcp_bridge.E004"])

    def test_unfold_model_admin_selection_and_fallback(self):
        from types import SimpleNamespace
        from django.contrib import admin
        from django_mcp_bridge.admin import _base_model_admin

        fake_unfold_admin = type("UnfoldModelAdmin", (admin.ModelAdmin,), {})
        with patch("django_mcp_bridge.admin.admin_theme", return_value="unfold"):
            with patch.dict("sys.modules", {"unfold": SimpleNamespace(), "unfold.admin": SimpleNamespace(ModelAdmin=fake_unfold_admin)}):
                self.assertIs(_base_model_admin(), fake_unfold_admin)
            with patch.dict("sys.modules", {"unfold": None, "unfold.admin": None}):
                self.assertIs(_base_model_admin(), admin.ModelAdmin)

    def test_token_creation_and_revocation_require_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(INDEX, {"operation": "issue", "label": "inspector"}).status_code, 403)
        response = client.get(INDEX)
        self.assertContains(response, "MCP &amp; Chat")
        csrf = client.cookies["csrftoken"].value
        issued = client.post(INDEX, {"operation": "issue", "label": "inspector", "can_write": "on",
                                     "csrfmiddlewaretoken": csrf})
        self.assertContains(issued, "Save this token now", status_code=201)
        raw = issued.context["new_token"]
        token = AgentToken.objects.get()
        self.assertNotEqual(token.digest, raw)
        self.assertNotContains(client.get(INDEX), raw)
        revoked = client.post(INDEX, {"operation": "revoke", "token": token.pk, "csrfmiddlewaretoken": csrf})
        self.assertEqual(revoked.status_code, 302)
        token.refresh_from_db()
        self.assertIsNotNone(token.revoked_at)

    @patch("django_mcp_bridge.chat.complete")
    def test_chat_uses_project_tools_and_keeps_private_history(self, complete):
        complete.side_effect = [
            ({"content": '{"tools":["site_tool"],"skills":[]}'}, 5),
            ({"tool_calls": [{"id": "one", "function": {"name": "site_tool", "arguments": "{}"}}]}, None),
            ({"content": "<b>Connected</b>"}, 20),
        ]
        response = self.client.post(CHAT, {"message": "What site is this?"}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["tools"], ["site_tool · completed"])
        self.assertIsNone(response.json()["total_tokens"])
        self.assertEqual(json.loads(complete.call_args.args[0][-1]["content"]), {"site": "admin"})
        thread = Conversation.objects.get()
        self.assertEqual(list(thread.messages.values_list("role", flat=True)), ["user", "tool", "assistant"])
        history = self.client.get(INDEX, {"conversation": thread.pk})
        self.assertContains(history, "&lt;b&gt;Connected&lt;/b&gt;")
        self.assertNotContains(history, 'class="mcp-bridge-message-usage"')
        other = get_user_model().objects.create_superuser(username="other", password="test", email="")
        self.client.force_login(other)
        self.assertEqual(self.client.get(INDEX, {"conversation": thread.pk}).status_code, 404)
        self.assertEqual(self.client.post(CHAT, {"conversation": str(thread.pk), "message": "Hi"},
                                          content_type="application/json").status_code, 404)
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(INDEX, {"operation": "delete_conversation",
                                                  "conversation": thread.pk}).status_code, 302)
        self.assertFalse(Conversation.objects.exists())

    @override_settings(MCP_BRIDGE={
        **settings.MCP_BRIDGE,
        "PROJECT_TOOLS": (*settings.MCP_BRIDGE["PROJECT_TOOLS"], "tests.project.table_tool"),
        "CHAT_DIRECT_RESULT_TOOLS": ("table_tool",),
    })
    @patch("django_mcp_bridge.chat.complete")
    def test_direct_result_is_rendered_without_sending_rows_to_provider(self, complete):
        complete.side_effect = [
            ({"content": '{"tools":["table_tool"],"skills":[]}'}, 2),
            ({"tool_calls": [{"id": "one", "function": {"name": "table_tool", "arguments": "{}"}}]}, 10),
        ]
        response = self.client.post(CHAT, {"message": "List records"}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["total_tokens"], 12)
        self.assertContains(response, "private-row")
        self.assertEqual(complete.call_count, 2)
        stage2_tools = {entry["function"]["name"] for entry in complete.call_args.args[1]}
        self.assertEqual(stage2_tools, {"table_tool", "admin_request_tools"})
        self.assertNotIn("private-row", json.dumps(complete.call_args.args[0]))

        thread = Conversation.objects.get()
        self.assertContains(self.client.get(INDEX, {"conversation": thread.pk}), "private-row")
        complete.side_effect = [
            ({"content": '{"tools":[],"skills":[]}'}, 3),
            ({"content": "Follow-up"}, 5),
        ]
        response = self.client.post(
            CHAT, {"conversation": str(thread.pk), "message": "Follow up"}, content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        context = json.dumps(complete.call_args.args[0])
        self.assertIn("A query displayed a table or chart directly", context)
        self.assertNotIn("private-row", context)

    @patch("django_mcp_bridge.chat.complete")
    def test_chat_can_commit_a_write_after_correcting_a_failed_preview(self, complete):
        def tool(name, arguments, call_id):
            return ({"tool_calls": [{"id": call_id, "function": {
                "name": name, "arguments": json.dumps(arguments),
            }}]}, None)

        before_preview = [
            tool("admin_enable_write_tools", {}, "enable-writes"),
            tool("admin_list_models", {}, "list"),
            tool("admin_describe_model", {"model": "auth.group"}, "describe"),
            tool("admin_describe_write", {"operation": "admin_save_record"}, "describe-write"),
            tool("admin_preview_change", {
                "operation": "admin_save_record", "inputs": {"model": "auth.group", "fields": {"name": ""}},
            }, "invalid-preview"),
        ]
        with override_settings(MCP_BRIDGE={
            **settings.MCP_BRIDGE, "CHAT_WRITES_ENABLED": True, "CHAT_TOOL_PIPELINE": False,
        }):
            for fallback in (False, True):
                with self.subTest(fallback=fallback):
                    group = f"Chat group {fallback}"
                    arguments = {"operation": "admin_save_record", "inputs": {
                        "model": "auth.group", "fields": {"name": group},
                    }}
                    steps = iter([*before_preview, tool("admin_preview_change", arguments, "preview")])

                    def completion(messages, tools, *, allow_tools=True, config=None):
                        last = messages[-1]
                        if last.get("tool_call_id") == "preview":
                            preview = json.loads(last["content"])
                            return tool("admin_commit_change", {
                                **arguments, "preview_id": preview["preview_id"],
                            }, "commit")
                        if last.get("tool_call_id") == "commit":
                            return ({} if fallback else {"content": "Group created."}), None
                        return next(steps)

                    complete.reset_mock()
                    complete.side_effect = completion
                    response = self.client.post(CHAT, {"message": "Create a group."}, content_type="application/json")

                    self.assertEqual(response.status_code, 200, response.content)
                    initial_tools = {tool["function"]["name"] for tool in complete.call_args_list[0].args[1]}
                    next_tools = {tool["function"]["name"] for tool in complete.call_args_list[1].args[1]}
                    self.assertIn("admin_enable_write_tools", initial_tools)
                    self.assertFalse(initial_tools & {"admin_preview_change", "admin_commit_change", "admin_describe_write"})
                    self.assertTrue({"admin_preview_change", "admin_commit_change", "admin_describe_write"} <= next_tools)
                    self.assertEqual(Group.objects.filter(name=group).count(), 1)
                    result = response.json()
                    self.assertIn("admin_preview_change · validation_failed", result["tools"])
                    self.assertEqual(result["tools"][-2:], [
                        "admin_preview_change · completed", "admin_commit_change · completed",
                    ])
                    expected = "Django admin committed a change" if fallback else "Group created."
                    self.assertIn(expected, result["reply"])

    @override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "CHAT_TOOL_PIPELINE": False})
    @patch("django_mcp_bridge.chat.build_opener")
    def test_chat_completions_uses_the_configured_endpoint_and_tool_schema(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value = b'{"choices":[{"message":{"content":"hello"}}],"usage":{"total_tokens":0}}'
        result = self.client.post(CHAT, {"message": "Hi"}, content_type="application/json")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["total_tokens"], 0)
        provider_request = opener.return_value.open.call_args.args[0]
        self.assertEqual(provider_request.full_url, "https://provider.example/v1/chat/completions")
        self.assertEqual(provider_request.headers["Authorization"], "Bearer test")
        payload = json.loads(provider_request.data)
        self.assertEqual(payload["model"], "test")
        tools = {entry["function"]["name"]: entry["function"] for entry in payload["tools"]}
        self.assertIn("admin_list_models", tools)
        self.assertEqual(
            tools["admin_load_chat_skill"]["parameters"]["properties"]["name"]["enum"],
            DEFAULT_SKILL_NAMES,
        )

    @override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "CHAT_TOOL_PIPELINE": False})
    @patch("django_mcp_bridge.chat.build_opener")
    def test_installed_skill_is_loaded_on_demand(self, opener):
        header = "---\nname: chart-users\ndescription: >\n  Chart user registrations.\n---\n"
        instructions = "Group registrations by joining date."
        with TemporaryDirectory() as directory:
            path = Path(directory) / "SKILL.md"
            path.write_text(header + "Old instructions.", encoding="utf-8")
            call_command("mcp_bridge_skills", "install", directory, verbosity=0)
            path.write_text(header + instructions, encoding="utf-8")
            call_command("mcp_bridge_skills", "install", str(path), verbosity=0)

        response = opener.return_value.open.return_value.__enter__.return_value
        call = {
            "id": "chart-skill", "type": "function", "function": {
                "name": "admin_load_chat_skill", "arguments": '{"name":"chart-users"}',
            },
        }
        response.read.side_effect = [
            json.dumps({"choices": [{"message": {"tool_calls": [call]}}]}).encode(),
            b'{"choices":[{"message":{"content":"Chart ready."}}]}',
        ]
        result = self.client.post(CHAT, {"message": "Chart users by date joined."}, content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["tools"], ["admin_load_chat_skill · completed"])
        first, second = [json.loads(call.args[0].data) for call in opener.return_value.open.call_args_list]
        self.assertIn("Chart user registrations.", json.dumps(first["tools"]))
        self.assertNotIn(instructions, json.dumps(first))
        self.assertEqual(json.loads(second["messages"][-1]["content"]), {
            "name": "chart-users", "instructions": instructions,
        })
        self.assertFalse(Conversation.objects.get().messages.filter(text__contains=instructions).exists())

        listing = StringIO()
        call_command("mcp_bridge_skills", "list", stdout=listing)
        self.assertEqual(listing.getvalue().splitlines(), sorted([*DEFAULT_SKILL_NAMES, "chart-users"]))
        call_command("mcp_bridge_skills", "remove", "chart-users", verbosity=0)
        self.assertFalse(ChatSkill.objects.filter(pk="chart-users").exists())

    @patch("django_mcp_bridge.chat.complete")
    def test_slash_skill_applies_to_the_current_turn(self, complete):
        skill = ChatSkill.objects.create(
            name="chart-users", description="Chart user registrations.", instructions="Group by joining date.",
        )
        staff = get_user_model().objects.create_user(username="skill-user", is_staff=True)
        ChatPreferences.objects.create(user=staff, selected_model=self.default_model)
        self.client.force_login(staff)
        page = self.client.get(INDEX)
        self.assertContains(page, 'data-skill="chart-users"')
        self.assertContains(page, skill.description)
        self.assertNotContains(page, skill.instructions)

        complete.return_value = {"content": "Chart ready."}, 0
        prompt = "/chart-users Chart new registrations this week."
        response = self.client.post(CHAT, {"message": prompt}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        messages, tools = complete.call_args.args
        self.assertEqual(messages[0]["content"].count(skill.instructions), 1)
        self.assertNotIn("admin_load_chat_skill", messages[0]["content"])
        tool_names = {tool["function"]["name"] for tool in tools}
        self.assertNotIn("admin_load_chat_skill", tool_names)
        self.assertIn("admin_list_models", tool_names)
        self.assertEqual(messages[-1], {"role": "user", "content": prompt})
        thread = Conversation.objects.get()
        self.assertEqual(thread.messages.get(role="user").text, prompt)
        self.assertFalse(thread.messages.filter(text__contains=skill.instructions).exists())

        response = self.client.post(
            CHAT, {"message": "How many registrations?", "conversation": str(thread.pk)},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn(skill.instructions, json.dumps(complete.call_args.args[0]))
        self.assertIn("admin_load_chat_skill", json.dumps(complete.call_args.args[1]))

    @patch("django_mcp_bridge.chat.complete")
    def test_chart_data_users_renders_without_a_provider_request(self, complete):
        with (
            patch("django_mcp_bridge.chat.tool_catalog", return_value=[{"name": "admin_user_registrations"}]),
            patch("django_mcp_bridge.chat.tool_call", return_value={
                "registrations": {timezone.localdate(self.user.date_joined).isoformat(): 1},
                "truncated": False,
            }) as legacy_query,
        ):
            response = self.client.post(CHAT, {"message": "/chart-data users"}, content_type="application/json")
        self.assertEqual(legacy_query.call_args.args[1:], ("admin_user_registrations", {}))

        self.assertEqual(response.status_code, 200, response.content)
        complete.assert_not_called()
        result = response.json()
        self.assertEqual(result["total_tokens"], 0)
        self.assertEqual(result["tools"], ["admin_user_registrations · completed"])
        self.assertTrue(result["reply"].startswith("```chart\n"))
        self.assertEqual(json.loads(result["reply"].splitlines()[1]), {
            "title": "User registrations by date",
            "labels": [timezone.localdate(self.user.date_joined).isoformat()],
            "values": [1],
        })
        message = Conversation.objects.get().messages.get(role="assistant")
        self.assertEqual(message.text, result["reply"])
        self.assertEqual(message.total_tokens, 0)

    @patch("django_mcp_bridge.chat.complete")
    def test_unknown_slash_skill_does_not_start_a_turn(self, complete):
        response = self.client.post(CHAT, {"message": "/missing Do something."}, content_type="application/json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "invalid_input")
        self.assertFalse(Conversation.objects.exists())
        complete.assert_not_called()

    def test_install_rejects_invalid_skill_metadata(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "SKILL.md"
            path.write_text("---\nname: '../chart'\ndescription: Chart users.\n---\nInstructions.", encoding="utf-8")
            with self.assertRaisesMessage(CommandError, "Use a skill name"):
                call_command("mcp_bridge_skills", "install", str(path), verbosity=0)
        self.assertCountEqual(ChatSkill.objects.values_list("name", flat=True), DEFAULT_SKILL_NAMES)

    def test_generic_tools_cannot_manage_chat_skills(self):
        request = RequestFactory().post(CHAT)
        request.user = self.user
        token, _ = issue_token(self.user, "skill test", True)
        model = ChatSkill._meta.label_lower
        config = {**settings.MCP_BRIDGE, "CHAT_WRITES_ENABLED": True}
        with override_settings(MCP_BRIDGE=config):
            for channel in (None, token):
                with self.subTest(channel="mcp" if channel else "chat"):
                    models = tool_call(request, "admin_list_models", {}, channel)["models"]
                    self.assertNotIn(model, [entry["model"] for entry in models])
                    with self.assertRaises(ToolError) as rejected:
                        tool_call(request, "admin_preview_change", {
                            "operation": "admin_save_record",
                            "inputs": {"model": model, "id": "chart-data", "fields": {}},
                        }, channel)
                    self.assertEqual(rejected.exception.code, "not_found")

    def test_chat_settings_offer_saved_models_and_a_related_add_link(self):
        ChatPreferences.objects.filter(user=self.user).delete()
        model = ChatModel.objects.create(
            name="Reporting model", model="reporting-model", base_url="https://provider.example/v1",
            encrypted_api_key=encrypt_api_key("shared", "reporting-token"), creator=self.user,
        )
        page = self.client.get(INDEX, {"panel": "chat"})
        self.assertContains(page, f'<option value="{model.pk}">Reporting model</option>', html=True)
        self.assertContains(page, "Select a chat model")
        for field in ("base_url", "model", "api_key"):
            self.assertNotContains(page, f'name="{field}"')
        add_url = reverse("admin:django_daisy_mcp_chatmodel_add")
        self.assertContains(page, f'href="{add_url}?')
        self.assertContains(page, "_popup=1")
        self.assertContains(page, 'id="add_id_selected_model"')

        page = self.client.post(INDEX, {"operation": "save_chat_preferences", "selected_model": model.pk}, follow=True)
        self.assertContains(page, f'<option value="{model.pk}" selected>Reporting model</option>', html=True)
        self.assertEqual(page.context["chat_model"], "reporting-model")
        self.assertEqual(ChatPreferences.objects.get(user=self.user).selected_model, model)

        with patch("django_mcp_bridge.admin.ChatModelAdmin.has_add_permission", return_value=False):
            page = self.client.get(INDEX)
        self.assertNotContains(page, 'id="add_id_selected_model"')
        self.assertContains(page, f'<option value="{model.pk}" selected>Reporting model</option>', html=True)

    @patch("django_mcp_bridge.chat.build_opener")
    def test_personal_settings_are_private_and_drive_chat_requests(self, opener):
        ChatPreferences.objects.filter(user=self.user).delete()
        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value = b'{"choices":[{"message":{"content":"hello"}}],"usage":{"total_tokens":60}}'
        data = {
            "operation": "save_chat_preferences", "model": "personal-model",
            "base_url": "https://personal.example/v1",
            "api_key": "personal-token", "token_budget": 100,
        }
        rejected = self.client.post(INDEX, {**data, "token_budget": -1})
        self.assertNotContains(rejected, "personal-token", status_code=400)
        self.assertFalse(ChatPreferences.objects.exists())
        page = self.client.post(INDEX, data, follow=True)
        self.assertContains(page, "Chat settings saved.")
        self.assertContains(page, '<span class="mcp-bridge-model" title="personal-model">personal-model</span>', html=True)
        self.assertNotContains(page, "personal-token")
        self.assertNotIn(b"personal-token", ChatPreferences.objects.get(user=self.user).encrypted_api_key)

        result = self.client.post(CHAT, {"message": "Hi"}, content_type="application/json").json()
        self.assertEqual(result["token_usage"], {"used": 60, "budget": 100, "remaining": 40})
        provider_request = opener.return_value.open.call_args.args[0]
        self.assertEqual(provider_request.headers["Authorization"], "Bearer personal-token")
        self.assertEqual(json.loads(provider_request.data)["model"], "personal-model")
        self.assertContains(self.client.get(INDEX), 'value="60"')

        other = get_user_model().objects.create_superuser(username="other", password="test", email="")
        self.client.force_login(other)
        self.assertNotContains(self.client.get(INDEX), "personal-model")
        ChatModel.objects.all().delete()
        self.assertEqual(self.client.post(CHAT, {"message": "Hi"}, content_type="application/json").status_code, 404)

        self.client.force_login(self.user)
        self.client.post(INDEX, {**data, "api_key": ""})
        result = self.client.post(CHAT, {"message": "Hello"}, content_type="application/json").json()
        self.assertEqual(result["token_usage"], {"used": 120, "budget": 100, "remaining": 0})
        self.assertEqual(opener.return_value.open.call_args.args[0].headers["Authorization"], "Bearer personal-token")

    def test_sidebar_save_preserves_existing_personal_provider_settings(self):
        ChatPreferences.objects.filter(user=self.user).delete()
        preferences = ChatPreferences.objects.create(
            user=self.user, model="personal-model", base_url="https://personal.example/v1",
            encrypted_api_key=encrypt_api_key(self.user.pk, "personal-token"),
        )
        page = self.client.post(INDEX, {
            "operation": "save_chat_preferences", "selected_model": "", "token_budget": 100,
        }, follow=True)
        self.assertContains(page, "Saved personal settings")
        self.assertEqual(page.context["chat_model"], "personal-model")
        saved = ChatPreferences.objects.get(user=self.user)
        self.assertEqual(saved.token_budget, 100)
        self.assertEqual(saved.base_url, preferences.base_url)
        self.assertEqual(saved.encrypted_api_key, preferences.encrypted_api_key)

    @patch("django_mcp_bridge.chat.complete")
    def test_reported_usage_survives_failed_turns_and_deleted_conversations(self, complete):
        complete.side_effect = [
            ({"tool_calls": [{"id": "one", "function": {"name": "site_tool", "arguments": "{}"}}]}, 30),
            ToolError("provider_error", "The provider timed out."),
        ]
        result = self.client.post(CHAT, {"message": "What site is this?"}, content_type="application/json")
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json()["token_usage"]["used"], 30)
        self.assertEqual(self.client.post(INDEX, {
            "operation": "delete_conversation", "conversation": result.json()["conversation"],
        }).status_code, 302)
        self.assertEqual(ChatPreferences.objects.get(user=self.user).tokens_used, 30)

    @patch("django_mcp_bridge.chat.build_opener")
    def test_personal_provider_url_requires_its_own_token(self, opener):
        ChatPreferences.objects.filter(user=self.user).delete()
        data = {
            "operation": "save_chat_preferences", "model": "my-model",
            "base_url": "https://personal.example/v1/chat/completions",
        }
        response = self.client.post(INDEX, data)
        self.assertContains(response, "Enter an API token for this provider URL.", status_code=400)
        self.assertFalse(ChatPreferences.objects.exists())
        response = self.client.post(INDEX, {**data, "base_url": "https://127.0.0.1/v1", "api_key": "local"})
        self.assertContains(response, "Enter a public HTTPS provider address.", status_code=400)

        self.assertEqual(self.client.post(INDEX, {**data, "api_key": "personal"}).status_code, 302)
        self.assertEqual(self.client.post(INDEX, data).status_code, 302)
        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value = b'{"choices":[{"message":{"content":"hello"}}]}'
        self.assertEqual(self.client.post(CHAT, {"message": "Hi"}, content_type="application/json").status_code, 200)
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://personal.example/v1/chat/completions")
        self.assertEqual(request.headers["Authorization"], "Bearer personal")
        self.assertEqual(self.client.post(INDEX, {**data, "base_url": "https://other.example"}).status_code, 400)
        self.assertEqual(ChatPreferences.objects.get(user=self.user).base_url, "https://personal.example/v1")

        ChatModel.objects.all().delete()
        self.assertEqual(self.client.post(INDEX, {**data, "base_url": ""}).status_code, 302)
        self.assertEqual(self.client.post(CHAT, {"message": "Hi"}, content_type="application/json").status_code, 404)

    def test_empty_chat_add_model_popup_and_auto_select(self):
        ChatPreferences.objects.all().delete()
        ChatModel.objects.all().delete()
        page = self.client.get(INDEX)
        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.context["chat_enabled"])
        add_url = reverse("admin:django_daisy_mcp_chatmodel_add", query={"_popup": 1, "activate_for_chat": 1})
        self.assertContains(page, 'id="add_id_chat_setup_model"')
        self.assertContains(page, f'href="{add_url.replace("&", "&amp;")}"')
        self.assertNotContains(page, 'name="api_key"')
        with patch("django_mcp_bridge.admin.ChatModelAdmin.has_add_permission", return_value=False):
            self.assertNotContains(self.client.get(INDEX), 'id="add_id_chat_setup_model"')
            self.assertEqual(self.client.get(add_url).status_code, 403)

        popup = self.client.get(add_url)
        self.assertContains(popup, 'name="_popup"')
        self.assertContains(popup, 'name="api_key"')

        invalid = self.client.post(add_url, {
            "_popup": "1",
            "name": "Local invalid",
            "model": "test",
            "base_url": "https://127.0.0.1/v1",
            "api_key": "secret",
        })
        self.assertContains(invalid, "Enter a public HTTPS provider address.")
        self.assertFalse(ChatModel.objects.exists())

        created = self.client.post(add_url, {
            "_popup": "1",
            "name": "Primary LLM",
            "model": "gpt-4o",
            "base_url": "https://provider.example/v1",
            "api_key": "shared-secret",
        })
        self.assertTemplateUsed(created, "admin/popup_response.html")
        page = self.client.get(INDEX)
        self.assertTrue(page.context["chat_enabled"])
        self.assertEqual(page.context["chat_model"], "gpt-4o")
        self.assertNotContains(page, 'id="add_id_chat_setup_model"')
        saved_model = ChatModel.objects.get(name="Primary LLM")
        self.assertEqual(ChatPreferences.objects.get(user=self.user).selected_model, saved_model)

        # Another user with no personal ChatPreferences automatically gets the configured model.
        other = get_user_model().objects.create_superuser(username="second-admin", password="test", email="")
        self.client.force_login(other)
        other_page = self.client.get(INDEX)
        self.assertTrue(other_page.context["chat_enabled"])
        self.assertEqual(other_page.context["chat_model"], "gpt-4o")

    @patch("django_mcp_bridge.chat.build_opener")
    def test_chat_model_extra_params_validation_and_forwarding(self, opener):
        ChatPreferences.objects.all().delete()
        ChatModel.objects.all().delete()
        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value = b'{"choices":[{"message":{"content":"ok"}}]}'

        add_url = reverse("admin:django_daisy_mcp_chatmodel_add")
        invalid_type = self.client.post(add_url, {
            "name": "Bad type", "model": "m",
            "base_url": "https://provider.example/v1", "api_key": "secret", "extra_params": "[]",
        })
        self.assertContains(invalid_type, "Enter a JSON object of key/value request parameters.")

        reserved = self.client.post(add_url, {
            "name": "Reserved", "model": "m",
            "base_url": "https://provider.example/v1", "api_key": "secret",
            "extra_params": '{"model": "hijack"}',
        })
        self.assertContains(reserved, "Reserved request keys cannot be overridden")
        self.assertFalse(ChatModel.objects.exists())

        created = self.client.post(add_url, {
            "name": "Reasoning model", "model": "gpt-6-luna",
            "base_url": "https://provider.example/v1", "api_key": "secret",
            "extra_params": '{"reasoning_effort": "none", "temperature": 0.2}',
        })
        self.assertEqual(created.status_code, 302)
        self.assertFalse(ChatPreferences.objects.exists())
        self.assertEqual(
            ChatModel.objects.get(name="Reasoning model").extra_params,
            {"reasoning_effort": "none", "temperature": 0.2},
        )
        reply = self.client.post(CHAT, {"message": "Hi"}, content_type="application/json")
        self.assertEqual(reply.status_code, 200)
        payload = json.loads(opener.return_value.open.call_args.args[0].data)
        self.assertEqual(payload["model"], "gpt-6-luna")
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertEqual(payload["temperature"], 0.2)

    @patch("django_mcp_bridge.chat.build_opener")
    def test_reasoning_models_stream_thinking_and_preserve_reasoning_content_across_tool_calls(self, opener):
        opener.return_value.open.side_effect = [
            completion_stream(
                completion_delta({"reasoning_content": "Need site info."}),
                completion_delta({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "site_tool", "arguments": "{}"}}]}),
                completion_delta({}, "tool_calls"),
            ),
            completion_stream(
                completion_delta({"reasoning_content": "Formatting answer."}),
                completion_delta({"content": "All set."}),
                completion_delta({}, "stop"),
            ),
        ]
        with override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "CHAT_TOOL_PIPELINE": False}):
            response = self.client.post(
                CHAT, {"message": "Which site?"}, content_type="application/json",
                HTTP_ACCEPT="application/x-ndjson",
            )
            events = [json.loads(line) for line in response.streaming_content]

        self.assertEqual(events[1], {"type": "reasoning", "text": "Need site info."})
        self.assertEqual(events[2], {"type": "reset"})
        self.assertEqual(events[3], {"type": "reasoning", "text": "Formatting answer."})
        self.assertEqual(events[4], {"type": "delta", "text": "All set."})
        self.assertEqual(events[-1]["reply"], "All set.")
        self.assertEqual(events[-1]["reasoning"], "Need site info.\n\nFormatting answer.")

        second_payload = json.loads(opener.return_value.open.call_args_list[1].args[0].data)
        assistant_tool_msg = next(msg for msg in second_payload["messages"] if msg.get("tool_calls"))
        self.assertEqual(assistant_tool_msg["reasoning_content"], "Need site info.")

    @patch("django_mcp_bridge.provider.socket.socket")
    @patch("django_mcp_bridge.provider.socket.getaddrinfo")
    def test_personal_provider_connection_uses_the_validated_address(self, addresses, make_socket):
        connection = PublicHTTPSConnection("provider.example", timeout=20)
        private = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))
        addresses.return_value = [private]
        with self.assertRaisesMessage(OSError, "public address"):
            connection.connect()
        make_socket.assert_not_called()
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))
        addresses.return_value = [private, public]
        with patch.object(connection._context, "wrap_socket") as wrap:
            connection.connect()
        make_socket.return_value.connect.assert_called_once_with(public[-1])
        wrap.assert_called_once_with(make_socket.return_value, server_hostname="provider.example")

    @patch("django_mcp_bridge.chat.build_opener")
    def test_chat_returns_gemini_thought_signature_with_tool_result(self, opener):
        call = {
            "id": "site-call",
            "type": "function",
            "function": {"name": "site_tool", "arguments": "{}"},
            "extra_content": {"google": {"thought_signature": "test-signature"}},
        }
        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.side_effect = [
            b'{"choices":[{"message":{"content":"{\\"tools\\":[\\"site_tool\\"],\\"skills\\":[]}"}}]}',
            json.dumps({"choices": [{"message": {"content": "Checking the site.", "tool_calls": [call]}}]}).encode(),
            b'{"choices":[{"message":{"content":"Connected"}}]}',
        ]
        result = self.client.post(CHAT, {"message": "What site is this?"}, content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        follow_up = json.loads(opener.return_value.open.call_args_list[2].args[0].data)
        assistant, tool = follow_up["messages"][-2:]
        self.assertEqual(assistant, {"role": "assistant", "content": "Checking the site.", "tool_calls": [call]})
        self.assertEqual(tool["tool_call_id"], call["id"])
        self.assertNotContains(self.client.get(INDEX), "test-signature")

    @patch("django_mcp_bridge.chat.MAX_ROUNDS", 2)
    @patch("django_mcp_bridge.chat.build_opener")
    def test_chat_requests_final_answer_with_tools_disabled_after_tool_rounds(self, opener):
        calls = [
            {"id": f"call-{index}", "type": "function", "function": {"name": "site_tool", "arguments": "{}"}}
            for index in range(2)
        ]
        messages = (
            [{"content": '{"tools":["site_tool"],"skills":[]}'}]
            + [{"tool_calls": [call]} for call in calls]
            + [{"content": "Connected."}]
        )
        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.side_effect = [
            json.dumps({"choices": [{"message": message}], "usage": {"total_tokens": tokens}}).encode()
            for message, tokens in zip(messages, (10, 20, 30, 40), strict=True)
        ]

        result = self.client.post(CHAT, {"message": "What site is this?"}, content_type="application/json")

        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["reply"], "Connected.")
        self.assertEqual(result.json()["total_tokens"], 100)
        thread = Conversation.objects.get(pk=result.json()["conversation"])
        self.assertEqual(thread.messages.get(role="assistant").total_tokens, 100)
        history = self.client.get(INDEX, {"conversation": thread.pk})
        self.assertContains(history, '<div class="mcp-bridge-message-usage">Tokens used 100</div>', html=True)
        requests = [json.loads(item.args[0].data) for item in opener.return_value.open.call_args_list]
        self.assertEqual(len(requests), 4)
        self.assertNotIn("tools", requests[0])
        self.assertEqual(requests[3]["tool_choice"], "none")
        self.assertEqual(requests[3]["tools"], requests[1]["tools"])
        self.assertEqual(
            [message["tool_call_id"] for message in requests[3]["messages"] if message["role"] == "tool"],
            [call["id"] for call in calls],
        )

    @patch("django_mcp_bridge.chat.build_opener")
    def test_chat_reports_provider_status_without_echoing_provider_error(self, opener):
        opener.return_value.open.side_effect = HTTPError(
            "https://provider.example/v1/chat/completions", 401, "private reason", {}, BytesIO(b"private body"),
        )
        with self.assertLogs("django_mcp_bridge.chat", level="WARNING") as logs:
            result = self.client.post(CHAT, {"message": "Hi"}, content_type="application/json")
        self.assertNotIn("private", str(logs.output))
        self.assertContains(result, "HTTP 401. Check the API key.", status_code=502)
        self.assertNotContains(result, "private", status_code=502)

    @patch("django_mcp_bridge.chat.build_opener")
    def test_chat_stream_yields_before_finishing_and_saves_final_reply(self, opener):
        opener.return_value.open.return_value = completion_stream(
            completion_delta({"content": "Hello"}),
            completion_delta({"content": " there"}),
            completion_delta({}, "stop"),
            {"choices": [], "usage": {"total_tokens": 25}},
        )
        response = self.client.post(CHAT, {"message": "Hi"}, content_type="application/json",
                                    HTTP_ACCEPT="application/x-ndjson")
        self.assertTrue(response.streaming)
        self.assertEqual(response.headers["Content-Type"], "application/x-ndjson")
        self.assertEqual(response.headers["X-Accel-Buffering"], "no")
        events = iter(response.streaming_content)
        started = json.loads(next(events))
        self.assertEqual(started["type"], "start")
        opener.return_value.open.assert_not_called()
        self.assertEqual(json.loads(next(events)), {"type": "delta", "text": "Hello"})
        thread = Conversation.objects.get(pk=started["conversation"])
        self.assertIsNotNone(thread.active_turn)
        self.assertFalse(thread.messages.filter(role="assistant").exists())
        delta, final = map(json.loads, events)
        self.assertEqual(delta, {"type": "delta", "text": " there"})
        self.assertEqual((final["type"], final["reply"], final["total_tokens"]), ("result", "Hello there", 25))
        self.assertEqual(final["token_usage"]["used"], 25)
        self.assertEqual(thread.messages.get(role="assistant").text, "Hello there")
        thread.refresh_from_db()
        self.assertIsNone(thread.active_turn)
        provider_request = opener.return_value.open.call_args.args[0]
        self.assertTrue(json.loads(provider_request.data)["stream"])

    @patch("django_mcp_bridge.chat.build_opener")
    def test_chat_stream_runs_tool_only_after_receiving_complete_call(self, opener):
        opener.return_value.open.side_effect = [
            completion_stream(
                completion_delta({"content": '{"tools":["site_tool"]}'}),
                completion_delta({}, "stop"),
                {"choices": [], "usage": {"total_tokens": 12}},
            ),
            completion_stream(
                completion_delta({"content": "Checking"}),
                completion_delta({"tool_calls": [
                    {"index": 0, "id": "call_", "function": {"name": "site_", "arguments": "{"},
                     "extra_content": {"google": {"thought_signature": "test-signature"}}},
                ]}),
                completion_delta({"tool_calls": [
                    {"index": 0, "id": "one", "function": {"name": "tool", "arguments": "}"}},
                ]}, "tool_calls"),
                {"choices": [], "usage": {"total_tokens": 3}},
            ),
            completion_stream(
                completion_delta({"content": "The site is admin."}),
                completion_delta({}, "stop"),
                {"choices": [], "usage": {"total_tokens": 8}},
            ),
        ]
        response = self.client.post(CHAT, {"message": "What site is this?"}, content_type="application/json",
                                    HTTP_ACCEPT="application/x-ndjson")
        events = [json.loads(line) for line in response.streaming_content]
        self.assertEqual([event["type"] for event in events], ["start", "delta", "reset", "delta", "result"])
        self.assertEqual(events[-1]["reply"], "The site is admin.")
        self.assertEqual(events[-1]["tools"], ["site_tool · completed"])
        self.assertEqual(events[-1]["total_tokens"], 23)
        final_request = json.loads(opener.return_value.open.call_args.args[0].data)
        self.assertEqual(final_request["messages"][-1]["tool_call_id"], "call_one")
        call = final_request["messages"][-2]["tool_calls"][0]
        self.assertEqual(call["extra_content"], {"google": {"thought_signature": "test-signature"}})

    @patch("django_mcp_bridge.chat.build_opener")
    def test_chat_stream_reports_truncated_provider_response(self, opener):
        opener.return_value.open.return_value = completion_stream(
            completion_delta({"content": "Partial"}),
            finished=False,
        )
        response = self.client.post(CHAT, {"message": "Hi"}, content_type="application/json",
                                    HTTP_ACCEPT="application/x-ndjson")
        events = [json.loads(line) for line in response.streaming_content]
        self.assertEqual([event["type"] for event in events], ["start", "delta", "result"])
        self.assertEqual(events[-1]["error"]["code"], "provider_error")
        thread = Conversation.objects.get(pk=events[-1]["conversation"])
        self.assertIsNone(thread.active_turn)
        self.assertNotEqual(thread.messages.get(role="assistant").text, "Partial")

    @patch("django_mcp_bridge.chat.build_opener")
    def test_chat_stream_handles_provider_that_rejects_stream_options(self, opener):
        opener.return_value.open.side_effect = [
            HTTPError("https://provider.example/v1/chat/completions", 400, "unsupported", {}, BytesIO()),
            BytesIO(b'{"choices":[{"message":{"content":"Hello"}}],"usage":{"total_tokens":10}}'),
        ]
        response = self.client.post(CHAT, {"message": "Hi"}, content_type="application/json",
                                    HTTP_ACCEPT="application/x-ndjson")
        events = [json.loads(line) for line in response.streaming_content]
        self.assertEqual([event["type"] for event in events], ["start", "result"])
        self.assertEqual(events[-1]["reply"], "Hello")
        self.assertEqual(events[-1]["token_usage"]["used"], 10)
        payloads = [json.loads(call.args[0].data) for call in opener.return_value.open.call_args_list]
        self.assertEqual([payload["stream"] for payload in payloads], [True, False])
        self.assertNotIn("stream_options", payloads[1])

    def test_upload_requires_bearer_and_write_scope(self):
        upload = lambda: SimpleUploadedFile("notes.txt", b"hello", content_type="text/plain")
        self.assertEqual(self.client.post(UPLOAD, {"file": upload()}).status_code, 401)
        _, read = issue_token(self.user, "read", False)
        self.assertEqual(self.client.post(UPLOAD, {"file": upload()},
                                          headers={"Authorization": "Bearer " + read}).status_code, 403)
        token, write = issue_token(self.user, "write", True)
        response = self.client.post(UPLOAD, {"file": upload()}, headers={"Authorization": "Bearer " + write})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(TemporaryUpload.objects.get(pk=response.json()["upload_id"]).channel, f"mcp:{token.pk}")

    @override_settings(MCP_BRIDGE={})
    def test_installed_plugin_has_no_routes_or_navigation_by_default(self):
        self.assertEqual(self.client.get(INDEX).status_code, 404)
        self.assertNotContains(self.client.get("/admin/"), "MCP &amp; Chat")


@override_settings(DEBUG=True)
class DisconnectTests(ChatSetup, TransactionTestCase):
    # Closing the response emits request_finished, which can close the real
    # PostgreSQL connection. Do not hold a TestCase transaction across it.
    @patch("django_mcp_bridge.chat.build_opener")
    def test_chat_stream_closes_provider_and_releases_turn_on_disconnect(self, opener):
        upstream = completion_stream(completion_delta({"content": "Partial"}))
        opener.return_value.open.return_value = upstream
        response = self.client.post(CHAT, {"message": "Hi"}, content_type="application/json",
                                    HTTP_ACCEPT="application/x-ndjson")
        events = iter(response.streaming_content)
        started = json.loads(next(events))
        self.assertEqual(json.loads(next(events))["type"], "delta")
        response.close()
        self.assertTrue(upstream.closed)
        thread = Conversation.objects.get(pk=started["conversation"])
        self.assertIsNone(thread.active_turn)
        self.assertIn("interrupted", thread.messages.get(role="assistant").text)


class ASGIChatTests(TransactionTestCase):
    @patch("django_mcp_bridge.chat.build_opener")
    def test_admin_chat_stream_releases_turn_on_asgi_disconnect(self, opener):
        user = get_user_model().objects.create_superuser(username="operator", password="test", email="")
        model = ChatModel.objects.create(
            name="Stream model", model="test", base_url="https://provider.example/v1",
            encrypted_api_key=encrypt_api_key("shared", "test"), creator=user,
        )
        ChatPreferences.objects.create(user=user, selected_model=model)
        self.client.force_login(user)
        self.client.get(INDEX)
        csrf = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        cookie = "; ".join(f"{name}={morsel.value}" for name, morsel in self.client.cookies.items())
        upstream = completion_stream(
            completion_delta({"content": "Hi"}),
            completion_delta({}, "stop"),
        )
        opener.return_value.open.return_value = upstream

        async def disconnect():
            application = get_asgi_application()

            async def pause_after_delta(scope, receive, send):
                async def send_with_pause(message):
                    await send(message)
                    if b'"type": "delta"' in message.get("body", b""):
                        # Model a client disconnect during a backpressured send.
                        await asyncio.Event().wait()

                await application(scope, receive, send_with_pause)

            connection = ApplicationCommunicator(pause_after_delta, {
                "type": "http", "method": "POST", "path": CHAT, "scheme": "http",
                "headers": [(b"host", b"testserver"), (b"cookie", cookie.encode()), (b"x-csrftoken", csrf.encode()),
                            (b"content-type", b"application/json"), (b"accept", b"application/x-ndjson")],
            })
            await connection.send_input({"type": "http.request", "body": b'{"message":"Hi"}'})
            self.assertEqual((await connection.receive_output())["status"], 200)
            started = json.loads((await connection.receive_output())["body"])
            self.assertEqual(json.loads((await connection.receive_output())["body"])["type"], "delta")
            await connection.send_input({"type": "http.disconnect"})
            await connection.wait()
            return started["conversation"]

        thread_id = asyncio.run(disconnect())
        self.assertTrue(upstream.closed)
        thread = Conversation.objects.get(pk=thread_id)
        self.assertIsNone(thread.active_turn)
        self.assertIn("interrupted", thread.messages.get(role="assistant").text)


@override_settings(DEBUG=True)
class MCPTransportTests(TransactionTestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(username="agent", password="test", email="")
        self.token, self.raw = issue_token(user, "test", True)
        self.application = mount_mcp(get_asgi_application())

    @override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "TOKEN_REQUESTS_PER_MINUTE": 1})
    async def test_token_rate_limit_returns_retry_header(self):
        self.addCleanup(cache.clear)
        headers = {"Authorization": "Bearer " + self.raw}
        async with AsyncClient(transport=ASGITransport(app=self.application), headers=headers) as http:
            with patch("django_mcp_bridge.limits.time", return_value=121):
                first = await http.post("http://testserver/mcp", headers={"Origin": "https://untrusted.example"}, json={})
                self.assertEqual(first.status_code, 403)
                # Transport rejections must not consume the token quota.
                lifespan = ApplicationCommunicator(self.application, {"type": "lifespan", "asgi": {"version": "3.0"}})
                await lifespan.send_input({"type": "lifespan.startup"})
                await lifespan.receive_output(timeout=5)
                try:
                    allowed = await http.post("http://testserver/mcp", json={})
                    self.assertNotEqual(allowed.status_code, 429)
                    blocked = await http.post("http://testserver/mcp", json={})
                    self.assertEqual(blocked.status_code, 429)
                    self.assertEqual(blocked.headers["Retry-After"], "59")
                finally:
                    await lifespan.send_input({"type": "lifespan.shutdown"})
                    await lifespan.receive_output(timeout=5)

    async def test_real_client_catalog_call_and_one_time_project_write(self):
        lifespan = ApplicationCommunicator(self.application, {"type": "lifespan", "asgi": {"version": "3.0"}})
        await lifespan.send_input({"type": "lifespan.startup"})
        self.assertEqual((await lifespan.receive_output(timeout=3))["type"], "lifespan.startup.complete")
        try:
            async with AsyncClient(transport=ASGITransport(app=self.application)) as http:
                rejected = await http.post("http://testserver/mcp", json={})
                self.assertEqual(rejected.status_code, 401)
                bad_origin = await http.post("http://testserver/mcp", headers={"Origin": "https://example.com"}, json={})
                self.assertEqual(bad_origin.status_code, 403)
            headers = {"Authorization": "Bearer " + self.raw}
            async with AsyncClient(transport=ASGITransport(app=self.application), headers=headers) as http:
                async with streamable_http_client("http://testserver/mcp", http_client=http) as (read, write):
                    async with ClientSession(read, write, read_timeout_seconds=5) as agent:
                        await agent.initialize()
                        tools = {tool.name: tool for tool in (await agent.list_tools()).tools}
                        self.assertIn("admin_list_models", tools)
                        self.assertIn("admin_aggregate", tools)
                        self.assertTrue(tools["admin_aggregate"].annotations.read_only_hint)
                        self.assertTrue(tools["admin_commit_change"].annotations.destructive_hint)
                        self.assertFalse(tools["admin_save_query"].annotations.read_only_hint)
                        self.assertIn("records", tools["admin_list_records"].output_schema["properties"])
                        self.assertIn("site_tool", tools)
                        self.assertNotIn("render_direct", tools["admin_aggregate"].input_schema["properties"])
                        invalid = await agent.call_tool("admin_list_records", {"model": "auth.group", "limit": 51})
                        self.assertTrue(invalid.is_error)
                        self.assertEqual(invalid.structured_content["error"]["details"]["expected"], 50)
                        stats = await agent.call_tool("admin_aggregate", {"model": "auth.group"})
                        self.assertFalse(stats.is_error, stats.structured_content)
                        self.assertEqual(stats.structured_content["rows"], [["Overall", 0]])
                        self.assertEqual((await agent.call_tool("site_tool", {})).structured_content, {"site": "admin"})
                        args = {"operation": "project_write", "inputs": {}}
                        preview = await agent.call_tool("admin_preview_change", args)
                        self.assertFalse(preview.is_error, preview.structured_content)
                        args["preview_id"] = preview.structured_content["preview_id"]
                        self.assertEqual((await agent.call_tool("admin_commit_change", args)).structured_content,
                                         {"committed": True})
                        replay = await agent.call_tool("admin_commit_change", args)
                        self.assertTrue(replay.is_error)
                        self.assertEqual(replay.structured_content["error"]["code"], "invalid_preview")
                        args = {"operation": "admin_save_record",
                                "inputs": {"model": "auth.group", "fields": {"name": "Agent group"}}}
                        preview = await agent.call_tool("admin_preview_change", args)
                        self.assertFalse(preview.is_error, preview.structured_content)
                        args["preview_id"] = preview.structured_content["preview_id"]
                        committed = await agent.call_tool("admin_commit_change", args)
                        self.assertFalse(committed.is_error, committed.structured_content)
                        self.assertTrue(await Group.objects.filter(name="Agent group").aexists())
        finally:
            await lifespan.send_input({"type": "lifespan.shutdown"})
            self.assertEqual((await lifespan.receive_output(timeout=3))["type"], "lifespan.shutdown.complete")

    async def test_expired_token_and_insecure_transport(self):
        await asyncio.wait_for(AgentToken.objects.filter(pk=self.token.pk).aupdate(expires_at=timezone.now() - timedelta(seconds=1)), 3)
        async with AsyncClient(transport=ASGITransport(app=self.application),
                               headers={"Authorization": "Bearer " + self.raw}) as http:
            self.assertEqual((await asyncio.wait_for(http.post("http://testserver/mcp", json={}), 3)).status_code, 401)
            with override_settings(DEBUG=False):
                self.assertEqual((await asyncio.wait_for(http.post("http://testserver/mcp", json={}), 3)).status_code, 403)


class PreviewConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_commits_of_the_same_preview_apply_once(self):
        user = get_user_model().objects.create_superuser(username="writer", password="test", email="")
        token, _ = issue_token(user, "write", True)
        request = RequestFactory().post("/mcp")
        request.user = user
        arguments = {"operation": "admin_save_record",
                     "inputs": {"model": "auth.group", "fields": {"name": "Concurrent group"}}}
        preview = tool_call(request, "admin_preview_change", arguments, token)
        arguments["preview_id"] = preview["preview_id"]
        barrier = Barrier(2)

        def commit():
            try:
                request = RequestFactory().post("/mcp")
                request.user = get_user_model().objects.get(pk=user.pk)
                barrier.wait(timeout=5)
                return tool_call(request, "admin_commit_change", arguments, token)
            except ToolError as error:
                return error.code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(commit), pool.submit(commit)
            outcomes = [first.result(timeout=10), second.result(timeout=10)]
        group = Group.objects.get(name="Concurrent group")
        self.assertCountEqual(outcomes, [{"id": str(group.pk), "url": f"/admin/auth/group/{group.pk}/change/"},
                                         "invalid_preview"])


class SpendingConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    @override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "CHAT_TOKEN_LIMIT": 100, "CHAT_PROMPT_OVERHEAD": 10})
    def test_only_one_simultaneous_request_can_reserve_the_last_tokens(self):
        from django_mcp_bridge.limits import reserve_completion

        user = get_user_model().objects.create_user(username="budget")
        preferences = ChatPreferences.objects.create(user=user)
        start = Barrier(2)

        def attempt():
            try:
                start.wait(timeout=5)
                with reserve_completion(preferences.pk, {"max_completion_tokens": 50}, 10) as usage:
                    usage["tokens"] = 70
                    return "accepted"
            except ToolError as error:
                return error.code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            submissions = [pool.submit(attempt) for _ in range(2)]
            self.assertCountEqual([job.result(timeout=10) for job in submissions], ["accepted", "budget_exceeded"])
        preferences.refresh_from_db()
        self.assertEqual(preferences.tokens_used, 70)
