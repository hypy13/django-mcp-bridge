import csv
from datetime import timedelta
from importlib import import_module
from io import StringIO
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from django_mcp_bridge.models import ChatModel, ChatPreferences, ChatSkill, Conversation, DirectQuery
from django_mcp_bridge.preferences import encrypt_api_key


@override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "PROJECT_TOOLS": ()})
class ReportingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_user(username="operator", is_staff=True)
        cls.staff.user_permissions.add(Permission.objects.get(content_type__app_label="auth", codename="view_group"))
        chat_model = ChatModel.objects.create(
            name="Test model", model="test", base_url="https://provider.example/v1",
            encrypted_api_key=encrypt_api_key("shared", "test"), creator=cls.staff,
        )
        ChatPreferences.objects.create(user=cls.staff, selected_model=chat_model)
        Group.objects.bulk_create(Group(name=name) for name in (
            "'plain", "=formula", "+formula", "-formula", "@formula", "\tformula", "\rformula",
        ))

    def setUp(self):
        self.client.force_login(self.staff)

    def turn(self, message, **extra):
        return self.client.post(reverse("django_mcp_bridge:chat"), {"message": message, **extra}, content_type="application/json")

    def choose(self, provider, name, arguments):
        provider.return_value = ({"tool_calls": [{"id": "query", "function": {
            "name": name, "arguments": json.dumps({"model": "auth.group", **arguments}),
        }}]}, 12)

    @patch("django_mcp_bridge.chat.complete")
    def test_exact_list_uses_the_saved_table_without_provider(self, provider):
        response = self.turn("List groups.")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["total_tokens"], 0)
        self.assertEqual(data["token_usage"]["used"], 0)
        self.assertEqual(data["tools"], ["admin_list_records · completed"])
        card = json.loads(data["reply"].splitlines()[1])
        query = DirectQuery.objects.get(pk=card["query_id"], user=self.staff)
        self.assertEqual(query.arguments, {"model": "auth.group"})
        self.assertEqual(len(card["rows"]), Group.objects.count())
        provider.assert_not_called()

    @patch("django_mcp_bridge.chat.complete")
    @patch("django_mcp_bridge.chat.accessible_models", return_value=[
        {"model": "auth.group", "label": "groups"},
        {"model": "directory.group", "label": "groups"},
    ])
    def test_ambiguous_exact_list_asks_for_a_model(self, models, provider):
        response = self.turn("list groups")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["total_tokens"], 0)
        self.assertIn("`list auth.group`", response.json()["reply"])
        self.assertIn("`list directory.group`", response.json()["reply"])
        self.assertFalse(DirectQuery.objects.exists())
        provider.assert_not_called()

    @patch("django_mcp_bridge.chat.complete")
    def test_sorted_list_can_recover_using_model_sort_fields(self, provider):
        def run_query(name, arguments, call_id):
            return ({"tool_calls": [{"id": call_id, "function": {
                "name": name, "arguments": json.dumps({"model": "auth.group", **arguments}),
            }}]}, 5)

        def complete(messages, tools, **kwargs):
            if not tools:
                return {"content": '{"tools":["admin_list_records"],"skills":[]}'}, 3
            self.assertIn("admin_describe_model", {tool["function"]["name"] for tool in tools})
            self.assertIn("omit sort and ordering", messages[0]["content"])
            if provider.call_count == 2:
                return run_query("admin_list_records", {"sort": ["-created_at"]}, "invalid-sort")
            if provider.call_count == 3:
                self.assertEqual(json.loads(messages[-1]["content"])["error"]["code"], "invalid_input")
                return run_query("admin_describe_model", {}, "describe")
            description = json.loads(messages[-1]["content"])
            self.assertIn("name", description["sort_fields"])
            return run_query("admin_list_records", {"sort": ["-name"], "fields": ["name"]}, "sorted")

        provider.side_effect = complete
        with patch.object(admin.site.get_model_admin(Group), "get_list_display", return_value=("name",)):
            response = self.turn("List groups in reverse alphabetical order")
        self.assertEqual(response.status_code, 200, response.content)
        card = json.loads(response.json()["reply"].splitlines()[1])
        query = DirectQuery.objects.get(pk=card["query_id"])
        self.assertEqual(query.arguments["sort"], ["-name"])
        self.assertEqual(card["rows"], [[name] for name in Group.objects.order_by("-name").values_list("name", flat=True)])
        self.assertEqual(provider.call_count, 4)

    @patch("django_mcp_bridge.chat.complete")
    def test_generic_chart_and_model_index(self, provider):
        self.choose(provider, "admin_aggregate", {"group_by": "name", "limit": 2, "default_view": "line"})
        response = self.turn("/chart-data group counts by name")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        card = json.loads(data["reply"].splitlines()[1])
        self.assertEqual(card["chart"]["default_view"], "line")
        self.assertEqual(card["chart"]["values"], [1, 1])
        self.assertEqual(card["rows"], [[label, 1] for label in card["chart"]["labels"]])
        self.assertIn("first 2", card["note"])
        provider.assert_called_once()
        prompt = provider.call_args.args[0][0]["content"]
        self.assertIn("auth.group: groups", prompt)
        self.assertNotIn("auth.user: users", prompt)
        self.assertNotIn(card["chart"]["labels"][0], prompt)

        provider.return_value = ({"content": "Ready."}, 4)
        self.assertEqual(self.turn("Thanks", conversation=data["conversation"]).status_code, 200)
        messages = json.dumps(provider.call_args.args[0])
        self.assertIn("displayed a table or chart", messages)
        self.assertNotIn(card["chart"]["labels"][0], messages)
        self.assertNotIn(card["query_id"], messages)

    @patch("django_mcp_bridge.chat.complete")
    def test_direct_table_pages_and_safe_csv_without_provider(self, provider):
        provider.side_effect = [
            ({"content": '{"tools":["admin_list_records"],"skills":[]}'}, 3),
            ({"tool_calls": [{"id": "query", "function": {
                "name": "admin_list_records",
                "arguments": json.dumps({"model": "auth.group", "fields": ["name"], "limit": 1}),
            }}]}, 12),
        ]
        response = self.turn("List group names")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        card = json.loads(data["reply"].splitlines()[1])
        self.assertEqual(card["columns"], ["name"])
        self.assertEqual(len(card["rows"]), 1)
        self.assertEqual(provider.call_count, 2)
        saved = DirectQuery.objects.get(pk=card["query_id"])
        self.assertNotIn("render_direct", saved.arguments)
        page_url = reverse("django_mcp_bridge:direct_query_page", args=[saved.pk])
        export_url = reverse("django_mcp_bridge:direct_query_export", args=[saved.pk])
        self.assertContains(self.client.get(reverse("django_mcp_bridge:index"), {"conversation": data["conversation"]}),
                            "data-query-page")
        page = self.client.get(page_url, {"offset": card["next_offset"]})
        self.assertEqual(page.status_code, 200, page.content)
        self.assertNotEqual(page.json()["rows"], card["rows"])
        self.assertEqual(self.client.get(page_url, {"offset": "-1"}).status_code, 400)
        exported = self.client.get(export_url)
        self.assertTrue(exported.streaming)
        rows = list(csv.reader(StringIO(b"".join(exported.streaming_content).decode(), newline="")))
        self.assertEqual(rows[0], ["name"])
        self.assertCountEqual(rows[1:], [[f"'{prefix}formula"] for prefix in "=+-@\t\r"] + [["'plain"]])
        self.assertEqual(provider.call_count, 2)

        self.client.logout()
        self.assertEqual(self.client.get(export_url).status_code, 302)
        another = get_user_model().objects.create_superuser(username="another")
        self.client.force_login(another)
        self.assertEqual(self.client.get(page_url, {"offset": 0}).status_code, 404)
        self.assertEqual(self.client.get(export_url).status_code, 404)
        self.client.force_login(self.staff)
        self.staff.user_permissions.clear()
        self.assertEqual(self.client.get(page_url, {"offset": 0}).status_code, 404)
        self.assertEqual(self.client.get(export_url).status_code, 404)
        self.staff.user_permissions.add(Permission.objects.get(content_type__app_label="auth", codename="view_group"))
        DirectQuery.objects.filter(pk=saved.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.get(page_url, {"offset": 0}).status_code, 404)
        self.assertEqual(self.client.get(export_url).status_code, 404)

    @patch("django_mcp_bridge.chat.complete")
    def test_aggregate_can_return_compact_data_for_reasoning(self, provider):
        self.choose(provider, "admin_aggregate", {"render_direct": False})
        table = self.turn("/chart-data count groups").json()
        card = json.loads(table["reply"].splitlines()[1])
        self.assertEqual(card["chart"]["default_view"], "table")
        schema = next(tool["function"]["parameters"] for tool in provider.call_args.args[1]
                      if tool["function"]["name"] == "admin_aggregate")
        self.assertNotIn("render_direct", schema["properties"])
        provider.assert_called_once()

        self.choose(provider, "admin_aggregate", {"render_direct": True, "default_view": "line"})
        aggregate_call = provider.return_value
        replies = []

        def complete(messages, tools, **kwargs):
            replies.append([message.copy() for message in messages])
            if len(replies) == 1:
                return {"content": '{"tools":["admin_aggregate"],"skills":[]}'}, 3
            if len(replies) == 2:
                return aggregate_call
            return {"content": "There are seven groups."}, 5

        provider.side_effect = complete
        response = self.turn("Explain the total", response_mode="ai_analysis", conversation=table["conversation"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["total_tokens"], 20)
        self.assertEqual(response.json()["reply"], "There are seven groups.")
        aggregate = json.loads(replies[2][-1]["content"])
        self.assertEqual(aggregate["rows"], [["Overall", 7]])
        self.assertNotIn("labels", aggregate)
        self.assertNotIn("values", aggregate)
        self.assertEqual(DirectQuery.objects.count(), 1)

    @patch("django_mcp_bridge.chat.complete")
    def test_analysis_receives_list_rows_and_opt_out_retains_legacy_reporting(self, provider):
        self.choose(provider, "admin_list_records", {"fields": ["name"], "limit": 1})
        query = provider.return_value

        def complete(messages, tools, **kwargs):
            if messages[-1]["role"] == "tool":
                records = json.loads(messages[-1]["content"])["records"]
                self.assertEqual(len(records), 1)
                self.assertIn("name", records[0]["fields"])
                return {"content": "One matching group."}, 5
            return query

        provider.side_effect = complete
        response = self.turn("/summarize-records describe the groups", response_mode="ai_analysis")
        self.assertEqual(response.json()["reply"], "One matching group.")
        self.assertFalse(DirectQuery.objects.exists())

        with override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "CHAT_DIRECT_BUILTIN_TOOLS": False}):
            page = self.client.get(reverse("django_mcp_bridge:index"))
            self.assertNotContains(page, 'name="response_mode"')
            response = self.turn("/summarize-records describe the groups")
            self.assertEqual(response.json()["reply"], "One matching group.")

    def test_chat_composer_mode_default_and_invalid_mode(self):
        page = self.client.get(reverse("django_mcp_bridge:index"))
        self.assertContains(page, 'name="response_mode"')
        self.assertContains(page, '<option value="table" selected>Table</option>', html=True)
        self.assertContains(page, '<option value="ai_analysis">AI analysis</option>', html=True)

        response = self.turn("List group names", response_mode="unknown")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_input")
        self.assertFalse(Conversation.objects.exists())

    def test_default_skills_migration_installs_reporting_defaults_and_preserves_edits(self):
        migration = import_module("django_mcp_bridge.migrations.0002_default_chat_skills")
        editor = SimpleNamespace(connection=connection)
        apps = MigrationExecutor(connection).loader.project_state([("django_daisy_mcp", "0001_initial")]).apps
        ChatSkill.objects.filter(pk="chart-data").delete()
        ChatSkill.objects.filter(pk="summarize-records").update(instructions="Operator customization.")
        migration.install_default_skills(apps, editor)
        self.assertIn("admin_aggregate", ChatSkill.objects.get(pk="chart-data").instructions)
        self.assertEqual(ChatSkill.objects.get(pk="summarize-records").instructions, "Operator customization.")

    def test_cleaning_expired_queries_preserves_live_queries(self):
        conversation = Conversation.objects.create(user=self.staff, title="Reports")
        now = timezone.now()
        for expiry in (now - timedelta(seconds=5), now + timedelta(days=1)):
            DirectQuery.objects.create(
                conversation=conversation, user=self.staff, tool="admin_aggregate",
                arguments={"model": "auth.group"}, expires_at=expiry,
            )
        call_command("cleanup_mcp_bridge", stdout=StringIO())
        self.assertEqual(DirectQuery.objects.count(), 1)
        self.assertGreater(DirectQuery.objects.get().expires_at, now)

    @patch("django_mcp_bridge.chat.complete")
    def test_chat_payload_compacts_schemas_and_defers_write_helpers(self, provider):
        with override_settings(MCP_BRIDGE={
            **settings.MCP_BRIDGE, "CHAT_WRITES_ENABLED": False, "CHAT_TOOL_PIPELINE": False,
        }):
            provider.return_value = ({"content": "Hello."}, 10)
            self.assertEqual(self.turn("Hi").status_code, 200)
            tools = {entry["function"]["name"]: entry["function"] for entry in provider.call_args.args[1]}
            self.assertNotIn("admin_related_choices", tools)
            self.assertIn("admin_list_actions", tools)
            self.assertIn("maxLength", json.dumps(tools["admin_aggregate"]["parameters"]))
            self.assertEqual(tools["admin_list_models"]["parameters"], {"type": "object", "properties": {}, "additionalProperties": False})

        writer = get_user_model().objects.create_superuser(username="writer")
        ChatPreferences.objects.create(user=writer, selected_model=ChatModel.objects.first())
        self.client.force_login(writer)
        provider.reset_mock()
        with override_settings(MCP_BRIDGE={
            **settings.MCP_BRIDGE, "CHAT_WRITES_ENABLED": True, "CHAT_TOOL_PIPELINE": False,
        }):
            provider.side_effect = [
                ({"tool_calls": [{"id": "enable", "function": {"name": "admin_enable_write_tools", "arguments": "{}"}}]}, 5),
                ({"content": "Ready."}, 5),
            ]
            self.assertEqual(self.turn("Edit a group").status_code, 200)
            first_tools = {entry["function"]["name"] for entry in provider.call_args_list[0].args[1]}
            second_tools = {entry["function"]["name"] for entry in provider.call_args_list[1].args[1]}
            self.assertFalse(first_tools & {"admin_related_choices", "admin_list_actions"})
            self.assertTrue({"admin_related_choices", "admin_list_actions"} <= second_tools)

    @patch("django_mcp_bridge.chat.MAX_ROUNDS", 1)
    @patch("django_mcp_bridge.chat.complete")
    def test_round_limit_fallback_keeps_last_tool_message(self, provider):
        provider.side_effect = [
            ({"content": '{"tools":["admin_list_models"],"skills":[]}'}, 2),
            ({"tool_calls": [{"id": "list", "function": {"name": "admin_list_models", "arguments": "{}"}}]}, 10),
            ({"content": "Done."}, 5),
        ]
        response = self.turn("List models")
        self.assertEqual(response.status_code, 200, response.content)
        third_messages = provider.call_args_list[2].args[0]
        self.assertEqual(third_messages[-1]["role"], "tool")
        self.assertIn("Finish the current turn", third_messages[0]["content"])
