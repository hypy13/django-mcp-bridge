from io import BytesIO
import json
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from django_mcp_bridge.models import ChatModel, ChatPreferences, ChatSkill, Conversation
from django_mcp_bridge.preferences import encrypt_api_key

CHAT = reverse("django_mcp_bridge:chat")


@override_settings(MCP_BRIDGE={
    **settings.MCP_BRIDGE,
    "CHAT_WRITES_ENABLED": True,
})
class ChatPipelineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser(username="pipeline", password="test", email="")
        cls.chat_model = ChatModel.objects.create(
            name="Main model", model="main-model", base_url="https://provider.example/v1",
            encrypted_api_key=encrypt_api_key("shared", "test"), creator=cls.user,
        )
        ChatPreferences.objects.create(user=cls.user, selected_model=cls.chat_model)

    def setUp(self):
        self.client.force_login(self.user)

    @patch("django_mcp_bridge.chat.build_opener")
    def test_simple_greetings_skip_tools_while_substantive_prompts_analyze(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        for greeting in ("Hi", "Thanks!", "سلام"):
            opener.reset_mock()
            response.read.return_value = b'{"choices":[{"message":{"content":"Hello!"}}],"usage":{"total_tokens":25}}'
            result = self.client.post(CHAT, {"message": greeting}, content_type="application/json")
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual(result.json()["total_tokens"], 25)
            opener.return_value.open.assert_called_once()
            payload = json.loads(opener.return_value.open.call_args.args[0].data)
            self.assertNotIn("tools", payload)
            self.assertIn("Reply briefly to the greeting", payload["messages"][0]["content"])

        for prompt in ("Hi, show me groups", "ok"):
            opener.reset_mock()
            response.read.side_effect = [
                b'{"choices":[{"message":{"content":"{\\"tools\\":[],\\"skills\\":[],\\"reply\\":\\"Answered.\\"}"}}],"usage":{"total_tokens":15}}',
            ]
            result = self.client.post(CHAT, {"message": prompt}, content_type="application/json")
            self.assertEqual(result.status_code, 200, result.content)
            first_payload = json.loads(opener.return_value.open.call_args_list[0].args[0].data)
            self.assertIn("Route this Django admin request.", first_payload["messages"][0]["content"])

    @patch("django_mcp_bridge.chat.complete")
    def test_pipeline_selects_only_needed_tools_and_preloads_skills(self, complete):
        skill = ChatSkill.objects.get(pk="chart-data")
        complete.side_effect = [
            ({"content": '```json\n{"tools": ["admin_aggregate"], "skills": ["chart-data"]}\n```'}, 10),
            ({"content": "Ready to chart."}, 20),
        ]
        response = self.client.post(CHAT, {"message": "Chart groups by name"}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["total_tokens"], 30)

        stage1_messages, stage1_tools = complete.call_args_list[0].args[:2]
        self.assertEqual(stage1_tools, [])
        self.assertIn("Tools:\n", stage1_messages[0]["content"])
        self.assertIn("- writes: ", stage1_messages[0]["content"])
        self.assertNotIn(skill.instructions, stage1_messages[0]["content"])

        stage2_messages, stage2_tools = complete.call_args_list[1].args[:2]
        tool_names = {tool["function"]["name"] for tool in stage2_tools}
        self.assertEqual(tool_names, {"admin_aggregate", "admin_request_tools"})
        self.assertNotIn("admin_load_chat_skill", tool_names)
        self.assertIn(skill.instructions, stage2_messages[0]["content"])
        thread = Conversation.objects.get()
        self.assertFalse(thread.messages.filter(text__contains=skill.instructions).exists())

    @patch("django_mcp_bridge.chat.complete")
    def test_pipeline_chat_mode_uses_history_without_tools(self, complete):
        complete.side_effect = [
            ({"content": '{"tools": [], "skills": [], "reply": "First answer."}'}, 10),
            ({"content": '{"tools": [], "skills": []}'}, 10),
            ({"content": "Second answer from history."}, 15),
        ]
        first = self.client.post(CHAT, {"message": "What can you do?"}, content_type="application/json")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["reply"], "First answer.")
        self.assertEqual(complete.call_count, 1)

        second = self.client.post(
            CHAT, {"message": "Explain that again", "conversation": first.json()["conversation"]},
            content_type="application/json",
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["reply"], "Second answer from history.")
        stage2_messages, stage2_tools = complete.call_args_list[2].args[:2]
        self.assertEqual(stage2_tools, [])
        self.assertNotIn("Models:", stage2_messages[0]["content"])
        self.assertIn("First answer.", json.dumps(stage2_messages))

    @patch("django_mcp_bridge.chat.complete")
    def test_pipeline_falls_back_on_invalid_router_output(self, complete):
        complete.side_effect = [
            ({"content": "not valid json"}, 5),
            ({"content": "Fallback response."}, 15),
        ]
        response = self.client.post(CHAT, {"message": "What is on this site?"}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["total_tokens"], 20)
        stage2_tools = {tool["function"]["name"] for tool in complete.call_args_list[1].args[1]}
        self.assertIn("admin_list_models", stage2_tools)
        self.assertIn("admin_load_chat_skill", stage2_tools)
        self.assertIn("admin_request_tools", stage2_tools)
        self.assertNotIn("site_tool", stage2_tools)

    @override_settings(MCP_BRIDGE={
        **settings.MCP_BRIDGE,
        "PROJECT_TOOLS": (*settings.MCP_BRIDGE["PROJECT_TOOLS"], "tests.project.table_tool"),
        "CHAT_DIRECT_RESULT_TOOLS": ("table_tool",),
        "CHAT_WRITES_ENABLED": True,
    })
    @patch("django_mcp_bridge.chat.complete")
    def test_request_tools_loads_direct_tools_writes_and_prunes_when_exhausted(self, complete):
        complete.side_effect = [
            ({"content": '{"tools": ["admin_list_models"], "skills": []}'}, 5),
            ({"tool_calls": [{"id": "req1", "function": {
                "name": "admin_request_tools",
                "arguments": json.dumps({"names": ["table_tool", "writes"]}),
            }}]}, 5),
            ({"tool_calls": [{"id": "bad", "function": {
                "name": "admin_request_tools",
                "arguments": json.dumps({"names": ["nonexistent_tool"]}),
            }}]}, 5),
            ({"content": "Loaded."}, 5),
        ]
        response = self.client.post(CHAT, {"message": "Check table and writes"}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)

        round2_messages, round2_tools = complete.call_args_list[2].args[:2]
        round2_names = {tool["function"]["name"] for tool in round2_tools}
        self.assertTrue({"admin_list_models", "table_tool", "admin_preview_change", "admin_commit_change"} <= round2_names)
        round3_messages = complete.call_args_list[3].args[0]
        req1_reply = json.loads(next(m["content"] for m in round3_messages if m.get("tool_call_id") == "req1"))
        self.assertEqual(req1_reply["direct_tools"], ["table_tool"])
        self.assertEqual(json.loads(round3_messages[-1]["content"])["error"]["code"], "invalid_input")

    @patch("django_mcp_bridge.chat.complete")
    def test_write_alias_in_router_unlocks_deferred_writes(self, complete):
        complete.side_effect = [
            ({"content": '{"tools": ["admin_preview_change"], "skills": []}'}, 5),
            ({"content": "Ready to preview."}, 5),
        ]
        response = self.client.post(CHAT, {"message": "Create a new group"}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        stage2_names = {tool["function"]["name"] for tool in complete.call_args_list[1].args[1]}
        self.assertTrue({"admin_preview_change", "admin_commit_change", "admin_describe_write"} <= stage2_names)

    @patch("django_mcp_bridge.chat.complete")
    def test_large_tool_and_skill_catalog_stays_compact(self, complete):
        extra_descriptors = [
            {
                "name": f"custom_tool_{idx}",
                "description": f"Custom reporting tool number {idx}. Extra details omitted from stage 1.",
                "input_schema": {
                    "type": "object",
                    "properties": {"arg": {"type": "string", "description": "Verbose schema text."}},
                },
            }
            for idx in range(30)
        ]
        for idx in range(8):
            ChatSkill.objects.create(
                name=f"extra-skill-{idx}",
                description=f"Extra skill {idx}.",
                instructions=f"Detailed instructions for skill {idx}.",
            )

        with patch("django_mcp_bridge.chat.tool_catalog", return_value=extra_descriptors):
            complete.side_effect = [
                ({"content": '{"tools": ["custom_tool_27"], "skills": ["extra-skill-3"]}'}, 10),
                ({"content": "Done."}, 10),
            ]
            response = self.client.post(CHAT, {"message": "Run custom report 27"}, content_type="application/json")
            self.assertEqual(response.status_code, 200, response.content)

            stage1_prompt = complete.call_args_list[0].args[0][0]["content"]
            self.assertNotIn("Verbose schema text.", stage1_prompt)
            self.assertNotIn("Extra details omitted from stage 1.", stage1_prompt)
            self.assertNotIn("Detailed instructions for skill", stage1_prompt)

            stage2_messages, stage2_tools = complete.call_args_list[1].args[:2]
            stage2_map = {tool["function"]["name"]: tool["function"] for tool in stage2_tools}
            self.assertEqual(set(stage2_map), {"custom_tool_27", "admin_request_tools"})
            self.assertNotIn("enum", stage2_map["admin_request_tools"]["parameters"]["properties"]["names"]["items"])
            self.assertIn("Detailed instructions for skill 3.", stage2_messages[0]["content"])
            self.assertNotIn("Detailed instructions for skill 4.", stage2_messages[0]["content"])

    def test_selected_model_and_personal_preferences_drive_config(self):
        from django_mcp_bridge.preferences import chat_config

        self.assertEqual(chat_config(None)["MODEL"], "main-model")
        self.assertEqual(chat_config(ChatPreferences.objects.get(user=self.user))["MODEL"], "main-model")

        ChatPreferences.objects.update_or_create(
            user=self.user,
            defaults={
                "selected_model": None,
                "base_url": "https://personal.example/v1",
                "model": "personal-model",
                "encrypted_api_key": encrypt_api_key(self.user.pk, "personal-token"),
            },
        )
        self.assertEqual(chat_config(ChatPreferences.objects.get(user=self.user))["MODEL"], "personal-model")
        ChatPreferences.objects.all().delete()
        ChatModel.objects.all().delete()
        self.assertEqual(chat_config(None), {})

    @patch("django_mcp_bridge.chat.complete")
    def test_explicit_skill_only_loads_when_invoked_by_slash_command(self, complete):
        ChatSkill.objects.create(
            name="sensitive-audit",
            description="Run sensitive audit steps.",
            instructions="Secret explicit workflow instructions.",
            load_mode=ChatSkill.LoadMode.EXPLICIT,
        )

        # Visible in the chat slash-command picker.
        page = self.client.get(reverse("django_mcp_bridge:index"))
        self.assertContains(page, 'data-skill="sensitive-audit"')

        # Not advertised to the prompt analyzer and not auto-loaded even if selected.
        complete.side_effect = [
            ({"content": '{"tools": [], "skills": ["sensitive-audit"]}'}, 10),
            ({"content": "Done without explicit skill."}, 10),
        ]
        response = self.client.post(CHAT, {"message": "Run sensitive audit"}, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        stage1_prompt = complete.call_args_list[0].args[0][0]["content"]
        stage2_prompt = complete.call_args_list[1].args[0][0]["content"]
        self.assertNotIn("sensitive-audit", stage1_prompt)
        self.assertNotIn("Secret explicit workflow instructions.", stage2_prompt)

        # Not advertised via admin_load_chat_skill when pipeline is disabled.
        with override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "CHAT_TOOL_PIPELINE": False}):
            complete.reset_mock()
            complete.side_effect = [({"content": "No skill."}, 10)]
            response = self.client.post(CHAT, {"message": "Run sensitive audit"}, content_type="application/json")
            self.assertEqual(response.status_code, 200)
            tools = {entry["function"]["name"]: entry["function"] for entry in complete.call_args.args[1]}
            self.assertNotIn("sensitive-audit", tools["admin_load_chat_skill"]["parameters"]["properties"]["name"]["enum"])

        # Loaded when explicitly invoked by the admin via /sensitive-audit in chat.
        complete.reset_mock()
        complete.side_effect = [({"content": "Explicitly invoked."}, 10)]
        response = self.client.post(CHAT, {"message": "/sensitive-audit check users"}, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Secret explicit workflow instructions.", complete.call_args.args[0][0]["content"])


class RoutingScaleTests(TestCase):
    def test_long_catalog_keeps_tail_matches_and_bounds_prompt_size(self):
        from django_mcp_bridge.chat import _routing_messages

        tools = [{"name": f"custom_{i}", "description": f"Report {i}. " + ("large" * 500)}
                 for i in range(1000)]
        skills = {f"skill-{i}": f"Skill {i}" for i in range(500)}
        messages, names, selected = _routing_messages(
            [{"role": "user", "content": "Run custom_999 with skill-498"}], tools, set(), skills, [],
        )
        self.assertIn("custom_999", names)
        self.assertIn("skill-498", selected)
        self.assertLessEqual(len(names), 64)
        self.assertLessEqual(len(selected), 24)
        self.assertLess(len(messages[0]["content"]), 11000)

    def test_overselection_keeps_a_small_initial_set(self):
        from django_mcp_bridge.chat import _parse_analysis

        tools = [f"tool_{i}" for i in range(30)]
        selection = _parse_analysis({"content": json.dumps({"tools": tools})}, set(tools), {})
        self.assertEqual(selection, ("tools", tools[:3], []))

    def test_aggregate_support_for_list_routing_is_catalog_scoped(self):
        from django_mcp_bridge.chat import _parse_analysis

        message = {"content": '{"tools":["admin_list_records"]}'}
        available = {"admin_aggregate", "admin_list_records"}
        self.assertEqual(_parse_analysis(message, available, {}, query="How many invoices?")[1],
                         ["admin_aggregate", "admin_list_records"])
        self.assertEqual(_parse_analysis(message, available, {}, query="List invoices")[1], ["admin_list_records"])
        self.assertEqual(_parse_analysis(message, {"admin_list_records"}, {}, query="How many?")[1],
                         ["admin_list_records"])


@override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, "CHAT_REQUIRE_TOOL_RESULT": True})
class RequiredResultTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(username="reports")
        model = ChatModel.objects.create(name="Test", model="test", base_url="https://provider.example/v1",
                                         encrypted_api_key=encrypt_api_key("shared", "test"))
        ChatPreferences.objects.create(user=user, selected_model=model)
        self.client.force_login(user)

    @patch("django_mcp_bridge.chat.complete")
    def test_rejects_unsupported_data_reply_and_ignores_router_prose(self, complete):
        complete.side_effect = [
            ({"content": '{"tools":[],"reply":"Invented total"}'}, 3),
            ({"content": "Invented total"}, 4),
        ]
        response = self.client.post(CHAT, {"message": "Count all groups"}, content_type="application/json")
        self.assertEqual(response.json()["error"]["code"], "no_tool_result")
        self.assertNotIn(b"Invented total", response.content)
        self.assertTrue(complete.call_args.kwargs["config"]["_require_call"])

    @patch("django_mcp_bridge.chat.complete")
    def test_accepts_answer_after_successful_tool(self, complete):
        complete.side_effect = [
            ({"content": '{"tools":["admin_aggregate"]}'}, 3),
            ({"tool_calls": [{"id": "q", "function": {"name": "admin_aggregate",
                                                     "arguments": '{"model":"auth.group"}'}}]}, 4),
            ({"content": "Zero groups."}, 2),
        ]
        response = self.client.post(CHAT, {"message": "Count groups", "response_mode": "ai_analysis"},
                                    content_type="application/json")
        self.assertEqual(response.json()["reply"], "Zero groups.")
        self.assertNotIn("_require_call", complete.call_args.kwargs["config"])

    @patch("django_mcp_bridge.chat.build_opener")
    def test_stream_suppresses_unverified_text(self, opener):
        from .test_plugin import completion_delta, completion_stream

        opener.return_value.open.side_effect = [
            completion_stream(completion_delta({"content": '{"tools":["admin_aggregate"]}'}), completion_delta({}, "stop")),
            completion_stream(completion_delta({"content": "Invented answer"}), completion_delta({}, "stop")),
        ]
        response = self.client.post(CHAT, {"message": "Count groups"}, content_type="application/json",
                                    HTTP_ACCEPT="application/x-ndjson")
        body = b"".join(response.streaming_content)
        self.assertNotIn(b"Invented answer", body)
        self.assertIn(b"no_tool_result", body)
        self.assertEqual(json.loads(opener.return_value.open.call_args.args[0].data)["tool_choice"], "required")
