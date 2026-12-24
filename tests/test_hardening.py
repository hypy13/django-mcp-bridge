import json
from unittest.mock import patch

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from jsonschema import Draft202012Validator

from django_mcp_bridge.limits import admit, execution_slot, reserve_completion
from django_mcp_bridge.models import ChatModel, ChatPreferences, ExecutionLease, Preview, ToolAudit
from django_mcp_bridge.preferences import encrypt_api_key
from django_mcp_bridge.service import issue_token, tool_call, tool_catalog
from django_mcp_bridge.tools import AdminTool, ToolContext, ToolDispatcher, ToolError, WritePlan


def configured(**options):
    return override_settings(MCP_BRIDGE={**settings.MCP_BRIDGE, **options})


class HardeningTests(TestCase):
    def setUp(self):
        self.request = RequestFactory().post("/mcp")
        self.user = self.request.user = get_user_model().objects.create_superuser(username="reader")
        self.token, self.secret = issue_token(self.user, "test", True)
        self.args = {"model": "auth.group"}

    def call(self, name, **arguments):
        return tool_call(self.request, name, arguments, self.token)

    def test_default_display_and_exclusion(self):
        Group.objects.create(name="Visible")
        site = admin.AdminSite("default_test")
        site.register(Group)
        for exclusions, expected in (({}, {"__str__": "Visible"}), ({"auth.group": ["name"]}, {})):
            context = ToolContext(site, self.request, excluded_fields=exclusions)
            data = ToolDispatcher().call(context, "admin_list_records", self.args)
            self.assertEqual(data["records"][0]["fields"], expected)

    def test_last_offset_is_not_end_of_data(self):
        Group.objects.bulk_create(Group(name=f"sample{i}") for i in range(10002))
        page = self.call("admin_list_records", **self.args, offset=10000, limit=1)
        self.assertIsNone(page["next_offset"])
        self.assertTrue(page["truncated"])
        self.assertEqual(page["reason"], "pagination_limit")
        self.assertFalse(self.call("admin_list_records", **self.args, offset=10000, limit=2)["truncated"])

    def test_partial_exports_are_rejected_before_sending_csv(self):
        saved = self.call("admin_save_query", tool="admin_list_records", inputs=self.args)
        page = {"columns": ["name"], "rows": [["first"]], "next_offset": 50}
        with patch("django_mcp_bridge.views._query_page", side_effect=[page, {**page, "truncated": True}]):
            response = self.client.get(saved["export_url"], secure=True, HTTP_AUTHORIZATION="Bearer " + self.secret)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "limit_exceeded")

    @configured(APPROVAL_REQUIRED_OPERATIONS=["admin_save_record"], REVIEW_FIELDS={"auth.group": ["name"]})
    def test_review_values_are_private_scoped_and_short_lived(self):
        obj = Group.objects.create(name="Earlier")
        preview = self.call("admin_preview_change", operation="admin_save_record",
                            inputs={**self.args, "id": str(obj.pk), "fields": {"name": "Later"}})
        row = Preview.objects.get(pk=preview["preview_id"])
        self.assertNotIn("Later", json.dumps(preview))
        self.assertNotIn("Later", json.dumps(row.summary))
        self.assertNotIn(b"Later", bytes(row.encrypted_review))
        self.client.force_login(self.user)
        response = self.client.get(preview["review_url"])
        self.assertContains(response, "Earlier")
        self.assertContains(response, "Later")
        with patch.object(admin.site.get_model_admin(Group), "get_queryset", return_value=Group.objects.none()):
            self.assertNotContains(self.client.get(preview["review_url"]), "Earlier")
        self.client.post(preview["review_url"], {"decision": "reject"})
        row.refresh_from_db()
        self.assertFalse(row.encrypted_review)

    @configured(ALLOWED_MODELS=["auth.group"])
    def test_deployment_scope_and_contracts(self):
        tools = {t["name"]: t for t in tool_catalog(self.request, self.token)}
        self.assertNotIn("site_tool", tools)
        for name, descriptor in tools.items():
            self.assertIn("annotations", descriptor)
            if name != "admin_commit_change":
                Draft202012Validator.check_schema(descriptor["output_schema"])
        for name in ("admin_list_models", "admin_list_records", "admin_describe_model", "admin_aggregate"):
            args = {} if name == "admin_list_models" else self.args
            data = self.call(name, **args)
            Draft202012Validator(tools[name]["output_schema"]).validate(data)
        self.assertEqual([x["model"] for x in self.call("admin_list_models")["models"]], ["auth.group"])

    def test_bad_project_output_rolls_back(self):
        def plan(context, args, lock=False):
            def apply():
                Group.objects.create(name="Should roll back")
                return {}
            return WritePlan({}, {}, apply)

        tool = AdminTool("make_group", "Create a group.", {"type": "object"}, plan, lambda ctx: True,
                         writes=True, output_schema={"type": "object", "required": ["id"]})
        with patch("django_mcp_bridge.service.project_tools", return_value=(tool,)):
            args = {"operation": tool.name, "inputs": {}}
            preview = self.call("admin_preview_change", **args)
            with self.assertRaises(ToolError) as error:
                self.call("admin_commit_change", preview_id=preview["preview_id"], **args)
        self.assertEqual(error.exception.code, "invalid_output")
        self.assertFalse(Group.objects.exists())

    @configured(TOKEN_REQUESTS_PER_MINUTE=1, USER_REQUESTS_PER_MINUTE=3, MAX_CONCURRENT_TOOLS=1)
    def test_limits_and_lease_cleanup(self):
        cache.clear()
        self.addCleanup(cache.clear)
        admit(self.request, self.token)
        with self.assertRaises(ToolError) as error:
            admit(self.request, self.token)
        self.assertEqual(error.exception.code, "rate_limited")
        admit(self.request)
        with self.assertRaises(ToolError):
            admit(self.request)
        with execution_slot(self.user, "TOOLS"):
            with self.assertRaises(ToolError) as error:
                self.call("admin_list_models")
            self.assertEqual(error.exception.code, "busy")
        self.assertFalse(ExecutionLease.objects.exists())
        self.call("admin_list_models")

    @configured(REPORT_MAX_QUERIES=1)
    def test_budget_errors_and_trace(self):
        with self.assertRaises(ToolError) as error:
            self.call("admin_list_records", **self.args)
        self.assertEqual(error.exception.code, "limit_exceeded")
        with self.assertRaises(ToolError) as error:
            self.call("admin_list_records", **self.args, limit=51)
        self.assertEqual(error.exception.details["expected"], 50)
        self.assertEqual(error.exception.details["path"], ["limit"])
        traces = list(ToolAudit.objects.all())
        self.assertEqual(len(traces), 2)
        self.assertIsNotNone(traces[0].trace_id)
        self.assertEqual(traces[0].trace_id, traces[1].trace_id)
        self.assertGreaterEqual(traces[0].duration_ms, 0)

    @configured(CHAT_SPEND_LIMIT_MICROS=200, CHAT_TOKEN_PRICE_MICROS=2, CHAT_PROMPT_OVERHEAD=10)
    def test_reservation_blocks_concurrent_spend_and_charges_missing_usage(self):
        prefs = ChatPreferences.objects.create(user=self.user)
        def reservation():
            return reserve_completion(prefs.pk, {"max_completion_tokens": 60}, 10)
        with reservation() as usage:
            with self.assertRaises(ToolError):
                with reservation():
                    self.fail("A concurrent request exceeded the budget")
            usage["tokens"] = 20
        with reservation():
            pass
        prefs.refresh_from_db()
        self.assertEqual((prefs.tokens_used, prefs.spent_micros), (100, 200))
        with self.assertRaises(ToolError):
            with reservation():
                self.fail("Exhausted budget")

    @configured(ENFORCE_PERSONAL_BUDGET=True, CHAT_TOKEN_LIMIT=10000)
    @patch("django_mcp_bridge.chat.build_opener")
    def test_provider_gate_blocks_before_network_and_reconciles(self, opener):
        model = ChatModel.objects.create(name="Demo", model="test", base_url="https://provider.example/v1",
                                         encrypted_api_key=encrypt_api_key("shared", "test"))
        prefs = ChatPreferences.objects.create(user=self.user, selected_model=model, token_budget=1)
        self.client.force_login(self.user)
        def ask():
            return self.client.post("/admin/mcp/chat/", {"message": "Hi"}, content_type="application/json")
        self.assertEqual(ask().status_code, 429)
        opener.assert_not_called()
        prefs.token_budget = 10000
        prefs.save(update_fields=["token_budget"])
        opener.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(
            {"choices": [{"message": {"content": "Hello"}}], "usage": {"total_tokens": 42}}
        ).encode()
        self.assertEqual(ask().status_code, 200)
        prefs.refresh_from_db()
        self.assertEqual(prefs.tokens_used, 42)
        body = json.loads(opener.return_value.open.call_args.args[0].data)
        self.assertEqual(body["max_completion_tokens"], 2048)

    @configured(ALLOWED_FIELDS={"auth.group": ["id"]})
    def test_allowlisted_fields_apply_to_queries_and_form_writes(self):
        Group.objects.create(name="Hidden name")
        data = self.call("admin_describe_model", **self.args)
        self.assertEqual(list(data["fields"]), ["id"])
        for name, options in (
            ("admin_list_records", {**self.args, "fields": ["name"]}),
            ("admin_aggregate", {**self.args, "group_by": "name"}),
            ("admin_preview_change", {"operation": "admin_save_record",
                                      "inputs": {**self.args, "fields": {"name": "New"}}}),
        ):
            with self.subTest(tool=name), self.assertRaises(ToolError) as error:
                self.call(name, **options)
            self.assertEqual(error.exception.code, "invalid_input")

    @configured(CHAT_SPEND_LIMIT_MICROS=100, USER_REQUESTS_PER_MINUTE=0, REVIEW_FIELDS={"auth.user": "email"})
    def test_configuration_checks(self):
        from django_mcp_bridge.apps import check_settings
        self.assertEqual({item.id for item in check_settings(None)},
                         {"django_mcp_bridge.E005", "django_mcp_bridge.E006", "django_mcp_bridge.E009"})

    @configured(REPORT_TIMEOUT_SECONDS=1)
    def test_slow_statement_stops_further_work(self):
        with patch("django_mcp_bridge.limits.monotonic", side_effect=[0, 0.1, 2]):
            with self.assertRaises(ToolError) as error:
                self.call("admin_aggregate", **self.args)
        self.assertEqual(error.exception.code, "limit_exceeded")

    @configured(MAX_CONCURRENT_CHATS=1, LEASE_SECONDS=30)
    def test_expired_lease_does_not_delete_replacement(self):
        from datetime import timedelta
        from django.utils import timezone

        original = execution_slot(self.user, "CHATS")
        original.__enter__()
        ExecutionLease.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        with execution_slot(self.user, "CHATS"):
            original.__exit__(None, None, None)
            self.assertEqual(ExecutionLease.objects.count(), 1)
        self.assertFalse(ExecutionLease.objects.exists())

    @configured(CHAT_TOKEN_LIMIT=10000, CHAT_MAX_COMPLETION_TOKENS=512)
    @patch("django_mcp_bridge.chat.build_opener")
    def test_interrupted_provider_reservation_and_lower_model_limit(self, opener):
        model = ChatModel.objects.create(name="Demo", model="test", base_url="https://provider.example/v1",
                                         extra_params={"max_tokens": 100, "n": 3},
                                         encrypted_api_key=encrypt_api_key("shared", "test"))
        prefs = ChatPreferences.objects.create(user=self.user, selected_model=model)
        opener.return_value.open.side_effect = TimeoutError()
        self.client.force_login(self.user)
        response = self.client.post("/admin/mcp/chat/", {"message": "Hi"}, content_type="application/json")
        self.assertEqual(response.status_code, 502)
        payload = opener.return_value.open.call_args.args[0].data
        self.assertEqual(json.loads(payload)["max_completion_tokens"], 100)
        self.assertEqual(json.loads(payload)["n"], 1)
        prefs.refresh_from_db()
        self.assertEqual(prefs.tokens_used, len(payload) + 1024 + 100)

    def test_public_dispatcher_and_service_report_same_recovery_details(self):
        context = ToolContext(admin.site, self.request)
        args = {"model": "auth.group", "limit": 75}
        with self.assertRaises(ToolError) as direct:
            ToolDispatcher().call(context, "admin_list_records", args)
        with self.assertRaises(ToolError) as service:
            self.call("admin_list_records", **args)
        self.assertEqual(direct.exception.as_dict(), service.exception.as_dict())
        self.assertEqual(direct.exception.details["expected"], 50)

    def test_errors_do_not_echo_arguments(self):
        with self.assertRaises(ToolError) as invalid:
            self.call("admin_list_records", model="auth.group", limit="private entry")
        self.assertNotIn("private entry", json.dumps(invalid.exception.as_dict()))
        self.assertEqual(invalid.exception.details["expected"], "integer")
