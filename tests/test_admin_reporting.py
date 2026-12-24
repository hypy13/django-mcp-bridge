from dataclasses import replace
from datetime import datetime, timezone as datetime_timezone

from django.contrib import admin
from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.test import RequestFactory, TestCase
from django.utils import timezone

from django_mcp_bridge.tools import ToolContext, ToolDispatcher, ToolError


class ReportingAdmin(admin.ModelAdmin):
    list_display = ("object_repr", "action_flag", "user")
    list_filter = ("action_flag", "user__password")
    search_fields = ("object_repr",)


class AdminReportingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.operator = users.objects.create_superuser(username="zeta")
        cls.other = users.objects.create_user(username="alpha", is_staff=True)
        content_type = ContentType.objects.get_for_model(users)
        for user, title, flag, time in (
            (cls.operator, "red one", ADDITION, datetime(2026, 1, 31, 22, tzinfo=datetime_timezone.utc)),
            (cls.other, "red two", CHANGE, datetime(2026, 2, 2, tzinfo=datetime_timezone.utc)),
            (cls.other, "blue", DELETION, datetime(2025, 12, 29, tzinfo=datetime_timezone.utc)),
        ):
            record = LogEntry.objects.create(user=user, content_type=content_type, object_repr=title, action_flag=flag)
            LogEntry.objects.filter(pk=record.pk).update(action_time=time)

    def setUp(self):
        self.site = admin.AdminSite("reporting")
        self.site.register(LogEntry, ReportingAdmin)
        self.site.register(get_user_model())
        self.request = RequestFactory().get("/admin/", {"existing": "preserved"})
        self.request.user = self.operator
        self.context = ToolContext(self.site, self.request)
        self.tools = ToolDispatcher()

    def aggregate(self, *, context=None, model="admin.logentry", **arguments):
        return self.tools.call(context or self.context, "admin_aggregate", {"model": model, **arguments})

    def test_rejected_ordering_reports_the_same_visible_choices_as_model_discovery(self):
        request = RequestFactory().get("/admin/")
        request.user = self.operator
        context = replace(self.context, request=request, excluded_fields={"admin.logentry": {"action_flag"}})
        arguments = {"model": "admin.logentry"}
        description = self.tools.call(context, "admin_describe_model", arguments)
        self.assertNotIn("action_flag", description["sort_fields"])

        for options in ({"sort": ["-action_flag"]}, {"ordering": "99"}):
            with self.subTest(options=options), self.assertRaises(ToolError) as error:
                self.tools.call(context, "admin_list_records", {**arguments, **options})
            self.assertEqual(error.exception.code, "invalid_input")
            self.assertEqual(error.exception.details["sort_fields"], description["sort_fields"])

    def test_numeric_metrics_and_overall_count(self):
        cases = {"sum": 6, "avg": 2, "min": 1, "max": 3}
        self.assertEqual(self.aggregate()["rows"], [["Overall", 3]])
        for metric, value in cases.items():
            with self.subTest(metric=metric):
                self.assertEqual(self.aggregate(metric=metric, field="action_flag")["values"], [value])
        for field in ("object_repr", "user"):
            with self.assertRaisesRegex(ToolError, "numeric field"):
                self.aggregate(metric="sum", field=field)
        self.assertEqual(self.aggregate(search="missing", metric="sum", field="action_flag")["rows"], [["Overall", None]])

    def test_groups_choices_relations_filters_and_ordering(self):
        result = self.aggregate(group_by="user", order_by="label_asc")
        self.assertEqual(result["rows"], [["alpha", 2], ["zeta", 1]])
        self.assertEqual(self.aggregate(group_by="object_repr", order_by="label_desc", limit=1)["labels"], ["red two"])
        result = self.aggregate(group_by="action_flag", search="red", order_by="label_desc", limit=1)
        self.assertEqual(result["rows"], [["Change", 1]])
        self.assertTrue(result["truncated"])
        self.assertEqual(self.aggregate(filters={"action_flag__exact": "1"})["values"], [1])
        self.assertEqual(dict(self.request.GET), {"existing": ["preserved"]})

    def test_date_buckets_use_active_timezone(self):
        with timezone.override("Asia/Tehran"):
            for suffix, expected in (
                ("day", ["2025-12-29", "2026-02-01", "2026-02-02"]),
                ("week", ["2025-12-29", "2026-01-26", "2026-02-02"]),
                ("month", ["2025-12-01", "2026-02-01"]),
                ("year", ["2025-01-01", "2026-01-01"]),
            ):
                with self.subTest(suffix=suffix):
                    self.assertEqual(self.aggregate(group_by=f"action_time__{suffix}")["labels"], expected)

    def test_hidden_and_excluded_fields_and_models(self):
        excluded = replace(self.context, excluded_fields={"admin.logentry": {"action_flag"}})
        for arguments in (
            {"group_by": "action_flag"}, {"metric": "sum", "field": "action_flag"},
            {"filters": {"action_flag__exact": "1"}},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ToolError):
                self.aggregate(context=excluded, **arguments)
        with self.assertRaises(ToolError):
            self.aggregate(model=get_user_model()._meta.label_lower, group_by="password")
        with self.assertRaises(ToolError):
            self.aggregate(filters={"user__password__exact": "hidden"})
        with self.assertRaises(ToolError):
            self.aggregate(context=replace(self.context, excluded_models={"admin.logentry"}))
        with self.assertRaises(ToolError):
            self.aggregate(context=replace(self.context, excluded_models={get_user_model()._meta.label_lower}), group_by="user")

    def test_scope_and_related_permissions(self):
        class ScopedUsers(admin.ModelAdmin):
            def get_queryset(self, request):
                return super().get_queryset(request).filter(pk=request.user.pk)

        self.site.unregister(get_user_model())
        self.site.register(get_user_model(), ScopedUsers)
        self.assertEqual(self.aggregate(group_by="user")["rows"], [["zeta", 1]])
        hidden_label = replace(self.context, excluded_fields={get_user_model()._meta.label_lower: {"username"}})
        self.assertEqual(self.aggregate(context=hidden_label, group_by="user")["labels"], [str(self.operator.pk)])
        self.other.user_permissions.add(Permission.objects.get(codename="view_logentry", content_type__app_label="admin"))
        self.request.user = self.other
        self.assertEqual(self.aggregate()["values"], [3])
        with self.assertRaises(ToolError):
            self.aggregate(group_by="user")
        self.request.user = self.operator
        self.site.unregister(get_user_model())
        with self.assertRaises(ToolError):
            self.aggregate(group_by="user")

    def test_source_queryset_limits_the_aggregate(self):
        class ScopedReportingAdmin(ReportingAdmin):
            def get_queryset(self, request):
                return super().get_queryset(request).filter(user=request.user)

        self.site.unregister(LogEntry)
        self.site.register(LogEntry, ScopedReportingAdmin)
        self.assertEqual(self.aggregate()["values"], [1])

    def test_multi_valued_joins_count_each_record_once(self):
        class JoinedGroups(admin.ModelAdmin):
            def get_queryset(self, request):
                return super().get_queryset(request).filter(permissions__codename__endswith="logentry")

        self.site.register(Group, JoinedGroups)
        group = Group.objects.create(name="Log entry readers")
        group.permissions.set(Permission.objects.filter(content_type__app_label="admin", codename__endswith="logentry"))
        self.assertGreater(JoinedGroups(Group, self.site).get_queryset(self.request).count(), 1)
        self.assertEqual(self.aggregate(model="auth.group")["values"], [1])

    def test_custom_object_permissions_fail_closed(self):
        class ObjectPermissions(ReportingAdmin):
            def has_view_or_change_permission(self, request, obj=None):
                return obj is None or obj.user_id == request.user.pk

        self.site.unregister(LogEntry)
        self.site.register(LogEntry, ObjectPermissions)
        with self.assertRaisesMessage(ToolError, "custom object permissions"):
            self.aggregate()
        records = self.tools.call(self.context, "admin_list_records", {"model": "admin.logentry", "fields": ["object_repr"]})
        self.assertEqual([record["fields"] for record in records["records"]], [{"object_repr": "red one"}])

    def test_projection_rejects_hidden_fields_and_keeps_default_display(self):
        arguments = {"model": "admin.logentry", "limit": 1}
        default = self.tools.call(self.context, "admin_list_records", arguments)
        projected = self.tools.call(self.context, "admin_list_records", {**arguments, "fields": ["action_time"]})
        self.assertEqual(set(default["records"][0]["fields"]), {"object_repr", "action_flag", "user"})
        self.assertEqual(set(projected["records"][0]["fields"]), {"action_time"})
        with self.assertRaises(ToolError):
            self.tools.call(self.context, "admin_list_records", {"model": get_user_model()._meta.label_lower, "fields": ["password"]})
