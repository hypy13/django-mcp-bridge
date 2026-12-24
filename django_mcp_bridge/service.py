"""Shared tool dispatch, authentication, and durable preview state."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
import hashlib
from io import BytesIO
import json
import logging
import secrets
from time import monotonic
from uuid import UUID, uuid4

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.backends.signed_cookies import SessionStore
from django.core.files.uploadedfile import UploadedFile
from django.core.serializers.json import DjangoJSONEncoder
from django.db import router
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.module_loading import import_string

from .limits import execution_slot, query_budget
from .conf import admin_site, can_access, option
from .models import AgentQuery, AgentToken, ChatModel, ChatSkill, DirectQuery, Preview, TemporaryUpload, ToolAudit
from .preferences import _key_cipher
from .results import BUILTIN_RESULTS, PAGINATED_RESULTS
from .tools import ToolContext, ToolDispatcher, ToolError
from .tools.api import validate_schema
from .tools.contracts import contract

logger = logging.getLogger(__name__)
TOKEN_PREFIX = "daisy_"
UPLOAD_LIMIT = 5 * 1024 * 1024
INPUT_LIMIT = 128 * 1024
OUTPUT_LIMIT = 256 * 1024
REFERENCE = {"type": "string", "format": "uuid", "maxLength": 36}


def _plugin_descriptor(name, description, properties, required):
    return {
        "name": name, "description": description,
        "input_schema": {
            "type": "object", "properties": properties, "required": required, "additionalProperties": False,
        },
    }


RECEIPT_TOOL = _plugin_descriptor(
    "admin_operation_status", "Look up a write preview or receipt. Use the preview ID after submitting a change.",
    {"receipt_id": REFERENCE}, ["receipt_id"],
)
QUERY_TOOLS = (
    _plugin_descriptor(
        "admin_save_query", "Validate and save a list, related-record list, or aggregate query for this token.",
        {"tool": {"type": "string", "enum": sorted(BUILTIN_RESULTS)}, "inputs": {"type": "object"}},
        ["tool", "inputs"],
    ),
    _plugin_descriptor(
        "admin_run_saved_query", "Re-run a saved query with live permissions. Override offset to load a list page.",
        {"query_id": REFERENCE, "offset": {"type": "integer", "minimum": 0, "maximum": 10000}}, ["query_id"],
    ),
)


def project_tools():
    return tuple(import_string(path) for path in option("PROJECT_TOOLS"))


def digest_token(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def issue_token(user, label, can_write, *, allowed_models=None, writable_models=None, write_operations=None):
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    token = AgentToken.objects.create(
        user=user, label=label, digest=digest_token(raw),
        allowed_models=_scope_values(allowed_models),
        writable_models=_scope_values(writable_models),
        write_operations=_scope_values(write_operations),
        can_write=bool(can_write and option("WRITES_ENABLED")),
        expires_at=timezone.now() + timedelta(days=option("TOKEN_DAYS")),
    )
    return token, raw


def _scope_values(values):
    return sorted(set(values)) if values is not None else None


def _scope_intersection(first, second):
    if first is None:
        return None if second is None else frozenset(second)
    return frozenset(first) if second is None else frozenset(first).intersection(second)


def authenticate(request):
    scheme, _, raw = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or len(raw) != 49 or not raw.startswith(TOKEN_PREFIX):
        return None
    token = AgentToken.objects.select_related("user").filter(
        digest=digest_token(raw), expires_at__gt=timezone.now(), revoked_at__isnull=True,
    ).first()
    if token is None or not token.user.is_active or not token.user.is_staff:
        return None
    request.user = token.user
    request.session = SessionStore()
    request._messages = FallbackStorage(request)
    prepare = option("PREPARE_AGENT_REQUEST")
    if prepare:
        import_string(prepare)(request)
    return token if can_access(request) else None


def _digest(namespace, value):
    try:
        encoded = json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ToolError("invalid_input", "Tool inputs must contain valid JSON values.") from None
    return salted_hmac("django-daisy-mcp." + namespace, encoded, algorithm="sha256").hexdigest()


def _uuid(value):
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


class PreviewStore:
    def __init__(self, user, channel):
        self.user = user
        self.channel = channel
        self.claimed = None

    def create_plan(self, operation, inputs, plan):
        approval = self.requires_approval(operation, inputs)
        encrypted = (
            _key_cipher(self.user.pk, "preview_inputs").encrypt(json.dumps(inputs).encode())
            if approval and self.channel == "chat" else b""
        )
        review = b""
        if approval and any(row["changes"] for row in plan.review_rows):
            data = json.dumps(plan.review_rows, cls=DjangoJSONEncoder, allow_nan=False).encode()
            review = _key_cipher(self.user.pk, "review").encrypt(data)
        preview = Preview.objects.create(
            encrypted_review=review,
            user=self.user, channel=self.channel, operation=operation, database=plan.database,
            input_digest=_digest("inputs", inputs), state_digest=_digest("state", plan.state),
            summary=plan.summary, encrypted_inputs=encrypted, status="awaiting_review" if approval else "pending",
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        result = {"preview_id": str(preview.pk), "changes": plan.summary}
        if approval:
            result.update(status=preview.status, review_url=_review_url(preview.pk))
        return result

    @staticmethod
    def requires_approval(operation, inputs):
        required = option("APPROVAL_REQUIRED_OPERATIONS")
        if operation == "admin_run_action" and inputs.get("action") == "delete_selected":
            return operation in required or "admin_delete_records" in required
        return operation in required

    def claim(self, key, operation, inputs):
        scoped = Preview.objects.filter(
            pk=_uuid(key), user=self.user, channel=self.channel, operation=operation,
            input_digest=_digest("inputs", inputs), expires_at__gt=timezone.now(),
        )
        candidate = scoped.first()
        if candidate and (
            candidate.status == "awaiting_review"
            or candidate.status == "pending" and candidate.approved_at is None and self.requires_approval(operation, inputs)
        ):
            if candidate.status == "pending":
                scoped.filter(status="pending", approved_at__isnull=True).update(status="awaiting_review")
            raise ToolError("approval_required", "Review this change in Django admin.", {"review_url": _review_url(key)})
        pending = scoped.filter(status="pending")
        if self.requires_approval(operation, inputs):
            pending = pending.filter(approved_at__isnull=False)
        if candidate is None or pending.update(status="running") != 1:
            raise ToolError("invalid_preview", "The preview is unavailable. Check the operation receipt before retrying.")
        self.claimed = candidate
        return candidate.database

    def check_state(self, key, state):
        if self.claimed.state_digest != _digest("state", state):
            raise ToolError("stale_preview", "The affected data changed. Create a new preview.")

    def check_summary(self, summary):
        if self.claimed.approved_at is not None and _digest("summary", summary) != _digest("summary", self.claimed.summary):
            raise ToolError("stale_preview", "The approved changes differ from the current preview. Create a new preview.")

    def finish(self, key, status):
        Preview.objects.filter(pk=key, status="running").update(
            status=status, finished_at=timezone.now(), encrypted_inputs=b"", encrypted_review=b"",
        )

    def finish_committed(self, key, metadata, database=None):
        Preview.objects.using(database).filter(pk=key, status="running").update(
            status="committed", finished_at=timezone.now(), encrypted_inputs=b"", encrypted_review=b"", result=metadata,
        )

    def finish_in_transaction(self, key, database, metadata):
        if router.db_for_write(Preview) != database:
            return False
        self.finish_committed(key, metadata, database)
        return True


def review_rows(request, preview, token):
    from .tools import get_admin, get_record, hidden_field

    if not preview.encrypted_review or preview.operation not in {"admin_save_record", "admin_bulk_edit"}:
        return []
    try:
        rows = json.loads(_key_cipher(request.user.pk, "review").decrypt(bytes(preview.encrypted_review)))
        with dispatch_session(request, token) as (_, context):
            label = preview.summary["model"]
            admin = get_admin(context, label)
            if (not context.allows_write_model(label) or "write" not in context.scopes
                    or (context.write_operations is not None and preview.operation not in context.write_operations)):
                return []
            allowed = context.review_fields.get(label, ())
            for row in rows:
                if row["id"] is None:
                    if not admin.has_add_permission(request):
                        return []
                else:
                    get_record(context, admin, row["id"], admin.has_view_or_change_permission)
                    get_record(context, admin, row["id"], admin.has_change_permission)
                row["changes"] = {key: value for key, value in row["changes"].items()
                                  if key in allowed and not hidden_field(context, admin, key)}
            return [row for row in rows if row["changes"]]
    except (InvalidToken, ToolError):
        return []


def approved_chat_inputs(preview):
    try:
        return json.loads(_key_cipher(preview.user_id, "preview_inputs").decrypt(bytes(preview.encrypted_inputs)))
    except InvalidToken:
        raise ToolError("invalid_preview", "The chat preview is unavailable. Create a new preview.") from None


def _review_url(key):
    try:
        return reverse("django_mcp_bridge:review", args=[key])
    except NoReverseMatch:
        return None


def operation_status(request, channel, key):
    preview = Preview.objects.filter(pk=_uuid(key), user=request.user, channel=channel).first()
    if preview is None:
        raise ToolError("not_found", "Operation receipt is unavailable.")
    status = preview.status
    if status in {"pending", "awaiting_review"} and preview.expires_at <= timezone.now():
        status = "expired"
    return {
        "receipt_id": str(preview.pk), "operation": preview.operation, "status": status,
        "changes": preview.summary, "result": preview.result, "finished_at": preview.finished_at,
        "review_url": _review_url(preview.pk) if status == "awaiting_review" else None,
    }


def _audit(request, channel, name, outcome, started):
    try:
        ToolAudit.objects.create(
            user=request.user, channel=channel, tool=name[:64], outcome=outcome[:32],
            trace_id=getattr(request, "mcp_trace_id", None), duration_ms=int((monotonic() - started) * 1000),
        )
    except Exception:
        logger.error("Could not store Django Admin tool audit metadata.")


@contextmanager
def dispatch_session(request, token=None):
    started = monotonic()
    channel = "mcp:%s" % token.pk if token else "chat"
    can_write = token.can_write if token else option("CHAT_WRITES_ENABLED")
    scopes = frozenset({"read", "write"} if can_write and option("WRITES_ENABLED") else {"read"})
    opened = []

    def open_upload(key):
        upload = TemporaryUpload.objects.filter(
            pk=_uuid(key), user=request.user, channel=channel, expires_at__gt=timezone.now(),
        ).first()
        if upload is None:
            raise ToolError("not_found", "Upload is unavailable.")
        file = UploadedFile(BytesIO(upload.data), upload.name, upload.content_type, len(upload.data))
        opened.append(file)
        return file

    operations = _scope_intersection(option("WRITE_OPERATIONS"), token.write_operations if token else None)
    excluded_models = frozenset(option("EXCLUDED_MODELS")) | {
        model._meta.label_lower for model in AgentToken._meta.app_config.get_models()
    }
    context = ToolContext(
        admin_site(), request, scopes=scopes, excluded_models=excluded_models,
        excluded_fields=option("EXCLUDED_FIELDS"), enabled_actions=frozenset(option("ENABLED_ACTIONS")),
        write_operations=operations,
        review_fields=option("REVIEW_FIELDS"), allowed_fields=option("ALLOWED_FIELDS"),
        allowed_models=_scope_intersection(option("ALLOWED_MODELS"), token.allowed_models if token else None),
        writable_models=_scope_intersection(None, token.writable_models if token else None),
        open_upload=open_upload, audit=lambda name, outcome: _audit(request, channel, name, outcome, started),
    )
    dispatcher = ToolDispatcher(project_tools(), PreviewStore(request.user, channel), validate_schema)
    try:
        yield dispatcher, context
    finally:
        for file in opened:
            file.close()


def _plugin_tools(request, token):
    if not request.user.is_active or not request.user.is_staff or not can_access(request):
        return ()
    return (RECEIPT_TOOL, *QUERY_TOOLS) if token else (RECEIPT_TOOL,)


def tool_catalog(request, token=None):
    with dispatch_session(request, token) as (dispatcher, context):
        return dispatcher.catalog(context) + [contract(dict(item)) for item in _plugin_tools(request, token)]


def saved_agent_query(token, key):
    query = AgentQuery.objects.filter(pk=_uuid(key), token=token, expires_at__gt=timezone.now()).first()
    if query is None or query.tool not in BUILTIN_RESULTS:
        raise ToolError("not_found", "Saved query is unavailable.")
    return query


def _run_plugin_tool(context, dispatcher, token, name, arguments):
    request = context.request
    descriptor = next((tool for tool in _plugin_tools(request, token) if tool["name"] == name), None)
    if descriptor is None:
        raise ToolError("not_found", "Tool is unavailable.")
    validate_schema(descriptor["input_schema"], arguments)
    if name == "admin_operation_status":
        status = operation_status(request, "mcp:%s" % token.pk if token else "chat", arguments["receipt_id"])
        if status["status"] == "committed":
            job = dispatcher.job_status(context, status["operation"], status["result"])
            if job is not None:
                status["job"] = job
        return status
    if name == "admin_save_query":
        tool = arguments["tool"]
        inputs = arguments["inputs"]
        dispatcher.call(context, tool, inputs)
        query = AgentQuery.objects.create(
            token=token, tool=tool, arguments=inputs,
            expires_at=timezone.now() + timedelta(days=option("HISTORY_DAYS")),
        )
        try:
            url = reverse("django_mcp_bridge:agent_query_export", args=[query.pk])
        except NoReverseMatch:
            url = None
        return {"query_id": str(query.pk), "export_url": url, "expires_at": query.expires_at}
    query = saved_agent_query(token, arguments["query_id"])
    inputs = {**query.arguments}
    if "offset" in arguments:
        if query.tool not in PAGINATED_RESULTS:
            raise ToolError("invalid_input", "This saved query does not use pagination.")
        inputs["offset"] = arguments["offset"]
    return dispatcher.call(context, query.tool, inputs)


def accessible_models(request):
    with dispatch_session(request) as (dispatcher, context):
        return dispatcher.call(replace(context, scopes=frozenset({"read"}), audit=None), "admin_list_models", {})["models"]


def tool_call(request, name, arguments, token=None):
    started = monotonic()
    if not hasattr(request, "mcp_trace_id"):
        request.mcp_trace_id = uuid4()
    outcome, audit_name = "failed", "unknown_tool"

    def capture(tool, _outcome):
        nonlocal audit_name
        audit_name = tool

    try:
        payload = json.dumps(arguments, allow_nan=False)
        if len(payload.encode()) > INPUT_LIMIT:
            raise ToolError("limit_exceeded", "Tool arguments are too large.")
        budget = query_budget() if name in {*BUILTIN_RESULTS, "admin_run_saved_query", "admin_save_query"} else nullcontext()
        with execution_slot(request.user, "TOOLS"), dispatch_session(request, token) as (dispatcher, context), budget:
            if name in {RECEIPT_TOOL["name"], *(tool["name"] for tool in QUERY_TOOLS)}:
                audit_name = name
                output = _run_plugin_tool(replace(context, audit=None), dispatcher, token, name, arguments)
            else:
                output = dispatcher.call(replace(context, audit=capture), name, arguments)
            data = json.dumps(output, cls=DjangoJSONEncoder, allow_nan=False)
        if len(data.encode()) > OUTPUT_LIMIT:
            raise ToolError("limit_exceeded", "Tool response is too large. Request fewer records or fields.")
        result = json.loads(data)
        outcome = "ok"
        return result
    except ToolError as error:
        outcome = error.code
        raise
    except Exception:
        # Exception messages can contain form fields, identifiers, or provider data.
        logger.error("MCP tool execution failed trace=%s tool=%s", request.mcp_trace_id, audit_name)
        raise ToolError("tool_failed", "The tool could not complete the operation.",
                        {"trace_id": str(request.mcp_trace_id),
                         "suggestion": "Check the receipt before retrying a write. Share the trace ID with support."}) from None
    finally:
        _audit(request, "mcp:%s" % token.pk if token else "chat", audit_name, outcome, started)


def transport_status(request):
    request.get_host()
    if not request.is_secure() and not settings.DEBUG:
        return 403
    origin = request.headers.get("Origin")
    if origin and origin not in option("MCP_ALLOWED_ORIGINS"):
        return 403
    return None
