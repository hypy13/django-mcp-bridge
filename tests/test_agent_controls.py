from unittest.mock import patch

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import RequestFactory, TestCase, override_settings

from django_mcp_bridge.tools import AdminTool, ToolError, WritePlan
from django_mcp_bridge.models import ChatModel, ChatPreferences, Preview
from django_mcp_bridge.preferences import encrypt_api_key
from django_mcp_bridge.service import issue_token, tool_call


class AgentControlTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username="operator", email="")
        self.request = RequestFactory().post("/mcp")
        self.request.user = self.user
        self.token, self.secret = issue_token(self.user, "reader", False, allowed_models=["auth.group"])

    def test_saved_query_and_export_recheck_scope_and_token(self):
        Group.objects.create(name="=formula")
        query = tool_call(self.request, "admin_save_query", {
            "tool": "admin_list_records", "inputs": {"model": "auth.group", "fields": ["name"]},
        }, self.token)
        args = {"query_id": query["query_id"]}
        self.assertEqual(len(tool_call(self.request, "admin_run_saved_query", args, self.token)["records"]), 1)
        other, _ = issue_token(self.user, "other", False)
        with self.assertRaises(ToolError):
            tool_call(self.request, "admin_run_saved_query", args, other)
        headers = {"Authorization": "Bearer " + self.secret}
        exported = self.client.get(query["export_url"], headers=headers, secure=True)
        self.assertEqual(exported.status_code, 200)
        self.assertIn(b"'=formula", b"".join(exported.streaming_content))
        with patch.object(admin.site.get_model_admin(Group), "get_queryset", return_value=Group.objects.none()):
            self.assertEqual(tool_call(self.request, "admin_run_saved_query", args, self.token)["records"], [])

    @override_settings(MCP_BRIDGE={
        **settings.MCP_BRIDGE, "CHAT_WRITES_ENABLED": True,
        "APPROVAL_REQUIRED_OPERATIONS": ("admin_save_record",),
    })
    def test_chat_approval_applies_exact_preview_and_consumes_encrypted_inputs(self):
        args = {"operation": "admin_save_record", "inputs": {"model": "auth.group", "fields": {"name": "Review me"}}}
        review = tool_call(self.request, "admin_preview_change", args)
        self.assertEqual(review["status"], "awaiting_review")
        row = Preview.objects.get(pk=review["preview_id"])
        self.assertNotIn(b"Review me", bytes(row.encrypted_inputs))
        self.assertFalse(Group.objects.filter(name="Review me").exists())
        model = ChatModel.objects.create(
            name="Review model", model="test", base_url="https://provider.example/v1",
            encrypted_api_key=encrypt_api_key("shared", "test"), creator=self.user,
        )
        ChatPreferences.objects.create(user=self.user, selected_model=model)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(review["review_url"]), "Approve and apply")
        self.assertEqual(self.client.post(review["review_url"], {"decision": "approve"}).status_code, 302)
        self.assertTrue(Group.objects.filter(name="Review me").exists())
        row.refresh_from_db()
        self.assertEqual(row.status, "committed")
        self.assertEqual(bytes(row.encrypted_inputs), b"")

    @override_settings(MCP_BRIDGE={
        **settings.MCP_BRIDGE, "CHAT_WRITES_ENABLED": True, "CHAT_TOOL_PIPELINE": False,
        "APPROVAL_REQUIRED_OPERATIONS": ("admin_save_record",),
    })
    @patch("django_mcp_bridge.chat.complete")
    def test_chat_emits_review_card_without_an_agent_commit(self, provider):
        provider.side_effect = [
            ({"tool_calls": [{"id": "enable", "function": {"name": "admin_enable_write_tools", "arguments": "{}"}}]}, 1),
            ({"tool_calls": [{"id": "preview", "function": {
                "name": "admin_preview_change",
                "arguments": '{"operation":"admin_save_record","inputs":{"model":"auth.group","fields":{"name":"Pending"}}}',
            }}]}, 1),
        ]
        model = ChatModel.objects.create(
            name="Review model", model="test", base_url="https://provider.example/v1",
            encrypted_api_key=encrypt_api_key("shared", "test"), creator=self.user,
        )
        ChatPreferences.objects.create(user=self.user, selected_model=model)
        self.client.force_login(self.user)
        reply = self.client.post("/admin/mcp/chat/", {"message": "Create a group"}, content_type="application/json")
        self.assertEqual(reply.status_code, 200, reply.content)
        self.assertIn("```daisy-review\n", reply.json()["reply"])
        self.assertEqual(provider.call_count, 2)
        self.assertFalse(Group.objects.filter(name="Pending").exists())


    def test_operation_receipt_loads_a_project_job_status(self):
        job_tool = AdminTool(
            name="queue_group_refresh", description="Queue refresh.", input_schema={"type": "object"},
            handler=lambda context, inputs, lock=False: WritePlan(
                {"model": "auth.group"}, {}, lambda: {"job_id": "abc", "private": "unpublished"},
                receipt=lambda result: {"job_id": result["job_id"]},
            ),
            permission=lambda context: context.user.is_superuser,
            writes=True, model="auth.group",
            receipt_status=lambda context, metadata: {"id": metadata["job_id"], "status": "queued"},
        )
        token, _ = issue_token(self.user, "writer", True, allowed_models=["auth.group"])
        with patch("django_mcp_bridge.service.project_tools", return_value=(job_tool,)):
            args = {"operation": job_tool.name, "inputs": {}}
            preview = tool_call(self.request, "admin_preview_change", args, token)
            tool_call(self.request, "admin_commit_change", {**args, "preview_id": preview["preview_id"]}, token)
            reference = {"receipt_id": preview["preview_id"]}
            receipt = tool_call(self.request, "admin_operation_status", reference, token)
            self.assertEqual(receipt["status"], "committed")
            self.assertEqual(receipt["result"], {"job_id": "abc"})
            self.assertEqual(receipt["job"], {"id": "abc", "status": "queued"})
            with self.assertRaises(ToolError):
                tool_call(self.request, "admin_operation_status", reference, self.token)
