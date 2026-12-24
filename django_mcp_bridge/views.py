from contextlib import closing
import csv
from datetime import timedelta
import json
import logging
import re
from shlex import quote
from tempfile import SpooledTemporaryFile
from uuid import UUID

from asgiref.sync import sync_to_async
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, RequestDataTooBig, ValidationError
from django.core.handlers.asgi import ASGIRequest
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, JsonResponse, StreamingHttpResponse
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.views.decorators.vary import vary_on_headers

from .tools import ToolError

from .chat import AI_ANALYSIS_MODE, MAX_PROMPT, TABLE_MODE, conversations, run_turn, stream_turn
from .conf import admin_site, admin_theme, can_access, option, provider_endpoint
from .forms import ChatModelSelect, ChatModelSelectionForm, ChatPreferencesForm
from .limits import admit
from .models import AgentToken, ChatModel, ChatPreferences, Conversation, DirectQuery, Preview, TemporaryUpload
from .preferences import chat_config, default_chat_model, save_chat_preferences, token_usage
from .results import BUILTIN_RESULTS, PAGINATED_RESULTS, result_card
from .service import (
    review_rows,
    UPLOAD_LIMIT, approved_chat_inputs, authenticate, issue_token, project_tools, saved_agent_query, tool_call, tool_catalog, transport_status,
)
from .skills import installed_skills, load_slash_skill

logger = logging.getLogger(__name__)
CHAT_STREAM_TYPE = "application/x-ndjson"

def navigation_link(site, request):
    if not option("UI_ENABLED") or site != admin_site() or not can_access(request, site):
        return None
    app_config = apps.get_app_config("django_daisy_mcp")
    try:
        return {
            "label": "MCP & Chat",
            "url": reverse("django_mcp_bridge:index"),
            "app_label": app_config.label,
            "icon": app_config.icon,
            "divider_title": getattr(app_config, "divider_title", ""),
            "priority": getattr(app_config, "priority", 0),
        }
    except NoReverseMatch:
        return None


def admin_page(view=None, *, metered=False):
    if view is None:
        return lambda handler: admin_page(handler, metered=metered)

    def page(request, *args, **kwargs):
        if not option("UI_ENABLED"):
            raise Http404
        site = admin_site()

        def permitted(request, *args, **kwargs):
            if not can_access(request, site):
                raise PermissionDenied
            if metered:
                try:
                    admit(request)
                except ToolError as error:
                    return _json_error(error, 429)
            return view(request, *args, **kwargs)

        return site.admin_view(permitted)(request, *args, **kwargs)

    return page


def _render_page(request, selected=None, new_token=None, status=200, chat_form=None):
    site = admin_site()
    request.current_app = site.name
    thread = selected
    if thread is None and request.GET.get("conversation"):
        try:
            thread = conversations(request.user).filter(pk=UUID(request.GET["conversation"])).first()
        except ValueError:
            pass
        if thread is None:
            raise Http404
    endpoint = None
    if option("MCP_ENABLED"):
        endpoint = option("MCP_PUBLIC_URL") or request.build_absolute_uri(option("MCP_PATH"))
    preferences = ChatPreferences.objects.filter(user=request.user).first()
    try:
        config = chat_config(preferences)
        provider_endpoint(config)
    except ImproperlyConfigured:
        chat_model = None
    else:
        chat_model = config["MODEL"]
    has_personal = bool(preferences and (preferences.base_url or preferences.model or preferences.encrypted_api_key))
    initial_model_id = preferences.selected_model_id if preferences and preferences.selected_model_id else None
    if initial_model_id is None and not has_personal:
        if (fallback := default_chat_model()) is not None:
            initial_model_id = fallback.pk
    if chat_form is None:
        chat_form = ChatModelSelectionForm(initial={
            "selected_model": initial_model_id,
            "token_budget": preferences.token_budget if preferences else None,
        })
    selected_model = chat_form.fields["selected_model"]
    if has_personal:
        selected_model.empty_label = _("Saved personal settings")
    can_add_model = site.is_registered(ChatModel) and site.get_model_admin(ChatModel).has_add_permission(request)
    selected_model.widget = ChatModelSelect(
        selected_model.widget,
        ChatPreferences._meta.get_field("selected_model").remote_field,
        site,
        can_add_related=can_add_model,
    )
    add_chat_model_url = None
    if not chat_model and can_add_model:
        add_chat_model_url = reverse(
            f"{site.name}:django_daisy_mcp_chatmodel_add",
            query={"_popup": 1, "activate_for_chat": 1},
        )
    chat_panel_open = not new_token and (chat_form.is_bound or request.GET.get("panel") == "chat")
    chat_panel_query = {"panel": "chat"}
    if thread:
        chat_panel_query["conversation"] = thread.pk
    threads = conversations(request.user).annotate(
        event_count=Count("messages"),
        tool_count=Count("messages", filter=Q(messages__role="tool")),
    ) if chat_model else Conversation.objects.none()
    curl_config = (
        f"curl {quote(endpoint)} "
        "-H 'Authorization: Bearer <your token>' "
        "-H 'Accept: application/json, text/event-stream' "
        "-H 'Content-Type: application/json' "
        """--data '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'"""
    ) if endpoint else None
    return render(request, "django_mcp_bridge/index.html", {
        **site.each_context(request), "title": "MCP & Chat", "admin_theme": admin_theme(),
        "endpoint": endpoint, "new_token": new_token, "allow_token_writes": option("WRITES_ENABLED"),
        "tokens": AgentToken.objects.filter(user=request.user, revoked_at__isnull=True,
                                             expires_at__gt=timezone.now()).order_by("-pk"),
        "client_config": json.dumps({"url": endpoint, "headers": {"Authorization": "Bearer <your token>"}}, indent=2)
        if endpoint else None,
        "curl_config": curl_config,
        "tools": tool_catalog(request),
        "chat_enabled": bool(chat_model),
        "chat_model": chat_model,
        "add_chat_model_url": add_chat_model_url,
        "chat_skills": installed_skills() if chat_model else {},
        "chat_form": chat_form,
        "chat_panel_open": chat_panel_open,
        "chat_settings_saved": request.GET.get("saved") == "chat",
        "chat_settings_url": reverse("django_mcp_bridge:index", query=chat_panel_query) + "#mcp-bridge-preferences",
        "token_usage": token_usage(preferences),
        "chat_writes": option("CHAT_WRITES_ENABLED"),
        "chat_response_modes": option("CHAT_DIRECT_BUILTIN_TOOLS"),
        "max_prompt": MAX_PROMPT,
        "threads": threads.order_by("-updated_at")[:50],
        "thread": thread,
        "transcript": list(reversed(list(thread.messages.order_by("-pk")[:100]))) if thread else (),
    }, status=status)


@sensitive_post_parameters("api_key")
@admin_page
@require_http_methods(["GET", "POST"])
def index(request):
    if request.method == "GET":
        return _render_page(request)
    operation = request.POST.get("operation")
    if operation == "save_chat_preferences":
        # Accept submissions from existing browser tabs with the old provider fields.
        legacy_fields = ("base_url", "model", "api_key")
        form_class = ChatPreferencesForm if any(field in request.POST for field in legacy_fields) else ChatModelSelectionForm
        form = form_class(request.POST)
        if not form.is_valid():
            return _render_page(request, status=400, chat_form=form)
        try:
            save_chat_preferences(request.user, form.cleaned_data)
        except ValidationError as exc:
            form.add_error("api_key", exc)
            return _render_page(request, status=400, chat_form=form)
        query = {"panel": "chat", "saved": "chat"}
        if request.GET.get("conversation"):
            query["conversation"] = request.GET["conversation"]
        return redirect(reverse("django_mcp_bridge:index", query=query))
    if operation == "issue" and option("MCP_ENABLED"):
        label = request.POST.get("label", "").strip()
        if not label or len(label) > 100:
            return JsonResponse({"error": "Use a token label between 1 and 100 characters."}, status=400)
        try:
            scopes = {
                name: _parse_token_scope(request.POST.get(name, ""), pattern)
                for name, pattern in (
                    ("allowed_models", r"[a-z0-9_]+\.[a-z0-9_]+"),
                    ("writable_models", r"[a-z0-9_]+\.[a-z0-9_]+"),
                    ("write_operations", r"[a-zA-Z0-9_-]{1,64}"),
                )
            }
        except ValueError:
            return _json_error(ToolError("invalid_input", "Use comma-separated model labels or write operation names."), 400)
        _, raw = issue_token(request.user, label, request.POST.get("can_write") == "on", **scopes)
        return _render_page(request, new_token=raw, status=201)
    if operation == "revoke":
        value = request.POST.get("token")
        if not value or not value.isdigit() or len(value) > 18:
            raise Http404
        changed = AgentToken.objects.filter(pk=int(value), user=request.user, revoked_at__isnull=True).update(
            revoked_at=timezone.now(),
        )
        if not changed:
            raise Http404
        return redirect(reverse("django_mcp_bridge:index", query={"conversation": request.GET["conversation"]})
                        if request.GET.get("conversation") else "django_mcp_bridge:index")
    if operation == "delete_conversation":
        try:
            key = UUID(request.POST.get("conversation", ""))
        except ValueError:
            raise Http404 from None
        deleted, _ = conversations(request.user).filter(pk=key, active_turn__isnull=True).delete()
        if not deleted:
            raise Http404
        return redirect("django_mcp_bridge:index")
    return JsonResponse({"error": "Unknown operation."}, status=400)


def _parse_token_scope(value, pattern):
    if not value.strip():
        return None
    items = [item.strip() for item in value.split(",")]
    if len(items) > 100 or any(len(item) > 200 or not re.fullmatch(pattern, item) for item in items):
        raise ValueError
    return items


@admin_page(metered=True)
@require_http_methods(["GET", "POST"])
def review(request, preview_id):
    site = admin_site()
    request.current_app = site.name
    now = timezone.now()
    preview = Preview.objects.filter(pk=preview_id, user=request.user).first()
    if preview is None:
        raise Http404
    token_active = None
    if preview.channel.startswith("mcp:"):
        token_active = AgentToken.objects.filter(
            pk=preview.channel.removeprefix("mcp:"), user=request.user, can_write=True,
            expires_at__gt=now, revoked_at__isnull=True,
        ).first()
    channel_active = (
        option("CHAT_WRITES_ENABLED") if preview.channel == "chat" else option("MCP_ENABLED") and token_active
    )
    reviewable = channel_active and option("WRITES_ENABLED") and preview.expires_at > now
    can_review = reviewable and preview.status == "awaiting_review"
    can_apply = (
        reviewable and preview.channel == "chat" and preview.status == "pending"
        and preview.approved_at is not None and bool(preview.encrypted_inputs)
    )
    if request.method == "POST":
        decision = request.POST.get("decision")
        if can_review and decision in {"approve", "reject"}:
            updates = {"status": "pending", "approved_at": now, "encrypted_review": b""}
            if decision == "reject":
                updates = {"status": "rejected", "finished_at": now, "encrypted_inputs": b"", "encrypted_review": b""}
            changed = Preview.objects.filter(
                pk=preview.pk, status="awaiting_review", expires_at__gt=timezone.now(),
            ).update(**updates)
            can_apply = changed and decision == "approve" and preview.channel == "chat" and bool(preview.encrypted_inputs)
        if can_apply and decision == "approve":
            try:
                inputs = approved_chat_inputs(preview)
                tool_call(request, "admin_commit_change", {
                    "operation": preview.operation, "inputs": inputs, "preview_id": str(preview.pk),
                })
            except ToolError as error:
                preview.refresh_from_db()
                return render(request, "django_mcp_bridge/review.html", {
                    **site.each_context(request), "title": _("Review agent change"), "admin_theme": admin_theme(), "preview": preview,
                    "summary": json.dumps(preview.summary, indent=2, ensure_ascii=False), "error": str(error),
                }, status=409)
        return redirect("django_mcp_bridge:review", preview_id=preview_id)
    return render(request, "django_mcp_bridge/review.html", {
        **site.each_context(request), "title": _("Review agent change"), "admin_theme": admin_theme(), "preview": preview,
        "can_review": can_review, "can_apply": can_apply, "summary": json.dumps(preview.summary, indent=2, ensure_ascii=False),
        "expired": preview.expires_at <= now,
        "review_rows": review_rows(request, preview, token_active) if can_review else [],
    })


def _json_error(error, status):
    response = JsonResponse({"error": error.as_dict()}, status=status)
    if error.code == "rate_limited":
        response["Retry-After"] = str(error.details["retry_after"])
    return response


def _saved_query(request, query_id):
    query = DirectQuery.objects.filter(
        pk=query_id, user=request.user, conversation__user=request.user, expires_at__gt=timezone.now(),
        conversation__in=conversations(request.user),
    ).first()
    if query is None:
        raise Http404
    if query.tool in BUILTIN_RESULTS and option("CHAT_DIRECT_BUILTIN_TOOLS"):
        return query
    if query.tool in option("CHAT_DIRECT_RESULT_TOOLS") and any(
        tool.name == query.tool and not tool.writes for tool in project_tools()
    ):
        return query
    raise Http404


def _query_page(request, query, offset=None, *, export=False, token=None):
    arguments = dict(query.arguments)
    if offset is not None:
        arguments["offset"] = offset
    if export and query.tool in PAGINATED_RESULTS:
        arguments["limit"] = 50
    return result_card(query.tool, arguments, tool_call(request, query.tool, arguments, token))


@admin_page(metered=True)
@require_GET
def direct_query_page(request, query_id):
    query = _saved_query(request, query_id)
    if query.tool not in PAGINATED_RESULTS:
        raise Http404
    raw_offset = request.GET.get("offset", "")
    if not raw_offset.isascii() or not raw_offset.isdecimal() or len(raw_offset) > 5 or int(raw_offset) > 10000:
        return _json_error(ToolError("invalid_input", "Use a page offset from 0 to 10000."), 400)
    try:
        return JsonResponse(_query_page(request, query, int(raw_offset)))
    except ToolError as error:
        return _json_error(error, 404 if error.code in {"not_found", "forbidden"} else 400)


class _CsvBuffer:
    def write(self, value):
        return value


def _csv_cell(value):
    if isinstance(value, str) and (
        value.startswith(("\t", "\r")) or value.lstrip().startswith(("=", "+", "-", "@"))
    ):
        return "'" + value
    return value


@admin_page(metered=True)
@require_GET
def direct_query_export(request, query_id):
    return _export_query(request, _saved_query(request, query_id))


@require_GET
def agent_query_export(request, query_id):
    if not option("MCP_ENABLED"):
        raise Http404
    status = transport_status(request)
    if status:
        return _json_error(ToolError("forbidden", "Export transport is unavailable."), status)
    token = authenticate(request)
    if token:
        try:
            admit(request, token)
        except ToolError as error:
            return _json_error(error, 429)
    if token is None:
        response = _json_error(ToolError("unauthorized", "Valid MCP bearer token required."), 401)
        response["WWW-Authenticate"] = "Bearer"
        return response
    try:
        query = saved_agent_query(token, query_id)
    except ToolError as error:
        return _json_error(error, 404)
    return _export_query(request, query, token=token)


def _export_query(request, query, *, token=None):
    paginated = query.tool in PAGINATED_RESULTS
    try:
        first = _query_page(request, query, 0 if paginated else None, export=True, token=token)
    except ToolError as error:
        return _json_error(error, 404 if error.code in {"not_found", "forbidden"} else 400)
    columns = first.get("columns")
    if not columns:
        raise Http404
    writer = csv.writer(_CsvBuffer())

    def rows():
        yield writer.writerow([_csv_cell(column) for column in columns])
        page = first
        while True:
            indices = {column: index for index, column in enumerate(page["columns"])}
            yield "".join(
                writer.writerow([_csv_cell(row[indices[column]]) if column in indices else "" for column in columns])
                for row in page["rows"]
            )
            if page.get("truncated"):
                raise ToolError("limit_exceeded", "Export would be incomplete. Narrow the query using filters.")
            offset = page.get("next_offset") if paginated else None
            if offset is None:
                break
            page = _query_page(request, query, offset, export=True, token=token)

    # Finish validation before returning 200. Spill large exports to disk.
    output = SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        for chunk in rows():
            output.write(chunk.encode("utf-8"))
        output.seek(0)
    except ToolError as error:
        output.close()
        return _json_error(error, 422)
    except BaseException:
        output.close()
        raise

    def chunks():
        with output:
            yield from iter(lambda: output.read(65536), b"")

    async def async_rows():
        iterator = chunks()
        next_chunk = sync_to_async(next)
        while (chunk := await next_chunk(iterator, None)) is not None:
            yield chunk

    return StreamingHttpResponse(
        async_rows() if isinstance(request, ASGIRequest) else chunks(), content_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="daisy-query.csv"', "Cache-Control": "private, no-store"},
    )


@transaction.non_atomic_requests
@admin_page(metered=True)
@require_POST
@vary_on_headers("Accept")
def chat(request):
    preferences = ChatPreferences.objects.filter(user=request.user).first()
    try:
        config = chat_config(preferences)
        provider_endpoint(config)
    except ImproperlyConfigured as exc:
        if preferences is None or (not preferences.selected_model_id and not preferences.base_url and default_chat_model() is None):
            raise Http404
        return _json_error(ToolError("provider_error", str(exc)), 400)
    try:
        payload = json.loads(request.body) if request.content_type == "application/json" and len(request.body) <= 32_768 else {}
        text = payload.get("message") if isinstance(payload, dict) else None
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_PROMPT:
            raise ValueError
        text = text.strip()
        key = UUID(payload["conversation"]) if payload.get("conversation") else None
    except (ValueError, TypeError, AttributeError, RequestDataTooBig, RecursionError):
        return _json_error(ToolError("invalid_input", "Enter a message up to 6,000 characters."), 400)
    response_mode = payload.get("response_mode", TABLE_MODE)
    if response_mode not in (TABLE_MODE, AI_ANALYSIS_MODE):
        return _json_error(ToolError("invalid_input", _("Select Table or AI analysis as the response mode.")), 400)
    if key:
        thread = conversations(request.user).filter(pk=key).first()
        if thread is None:
            raise Http404
    try:
        skill = load_slash_skill(text)
    except ToolError as error:
        return _json_error(error, 400)
    if not key:
        thread = Conversation.objects.create(user=request.user, title=" ".join(text.split())[:120])
    if preferences is None:
        preferences, _created = ChatPreferences.objects.get_or_create(user=request.user)
    if request.get_preferred_type(["application/json", CHAT_STREAM_TYPE]) == CHAT_STREAM_TYPE:
        events = _chat_events(request, thread, text, preferences, config, skill, response_mode)
        body = _AsyncChatEvents(events) if isinstance(request, ASGIRequest) else events
        return StreamingHttpResponse(body, content_type=CHAT_STREAM_TYPE, headers={
            "X-Accel-Buffering": "no",
            "Content-Encoding": "identity",
        })
    try:
        reply, summaries, total_tokens, reasoning = run_turn(
            request, thread, text, preferences, config, skill=skill, response_mode=response_mode,
        )
    except ToolError as error:
        result = {"error": error.as_dict()}
        status = {"busy": 409, "budget_exceeded": 429}.get(error.code, 502)
    else:
        result = {"reply": reply, "tools": summaries, "total_tokens": total_tokens}
        if reasoning:
            result["reasoning"] = reasoning
        status = 200
    return JsonResponse(_chat_result(thread, preferences, result), status=status)


def _chat_result(thread, preferences, result):
    counts = thread.messages.aggregate(
        event_count=Count("pk"),
        tool_count=Count("pk", filter=Q(role="tool")),
    )
    preferences.refresh_from_db(fields=["token_budget", "tokens_used"])
    return {
        "conversation": str(thread.pk), "title": thread.title, **counts, **result,
        "token_usage": token_usage(preferences),
    }


def _chat_events(request, thread, text, preferences, config, skill, response_mode):
    turn = stream_turn(request, thread, text, preferences, config, skill=skill, response_mode=response_mode)
    with closing(turn):
        try:
            while True:
                event = next(turn)
                yield json.dumps(event) + "\n"
        except StopIteration as end:
            reply, summaries, total_tokens, reasoning = end.value
            result = {"reply": reply, "tools": summaries, "total_tokens": total_tokens}
            if reasoning:
                result["reasoning"] = reasoning
        except ToolError as error:
            result = {"error": error.as_dict()}
    yield json.dumps({"type": "result", **_chat_result(thread, preferences, result)}) + "\n"


class _AsyncChatEvents:
    def __init__(self, events):
        self.events = events

    def __aiter__(self):
        return self

    async def __anext__(self):
        event = await sync_to_async(next)(self.events, None)
        if event is None:
            raise StopAsyncIteration
        return event

    def close(self):
        self.events.close()


def _upload(request, channel):
    reported = request.META.get("CONTENT_LENGTH")
    if reported and (not reported.isdigit() or int(reported) > UPLOAD_LIMIT + 65_536):
        return _json_error(ToolError("limit_exceeded", "Uploads are limited to 5 MiB."), 413)
    files = request.FILES.getlist("file")
    if len(files) != 1 or len(request.FILES) != 1:
        return _json_error(ToolError("invalid_input", "Submit one multipart file named file."), 400)
    file = files[0]
    if file.size > UPLOAD_LIMIT:
        return _json_error(ToolError("limit_exceeded", "Uploads are limited to 5 MiB."), 413)
    upload = TemporaryUpload.objects.create(
        user=request.user, channel=channel, name=file.name,
        content_type=(file.content_type or "application/octet-stream")[:200], data=file.read(),
        expires_at=timezone.now() + timedelta(minutes=15),
    )
    return JsonResponse({"upload_id": str(upload.pk), "expires_at": upload.expires_at}, status=201)


@admin_page(metered=True)
@require_POST
def chat_upload(request):
    if not option("CHAT_WRITES_ENABLED"):
        raise Http404
    preferences = ChatPreferences.objects.filter(user=request.user).first()
    try:
        provider_endpoint(chat_config(preferences))
    except ImproperlyConfigured:
        raise Http404
    return _upload(request, "chat")


@csrf_exempt
@require_POST
def agent_upload(request):
    if not option("MCP_ENABLED"):
        raise Http404
    status = transport_status(request)
    if status:
        return _json_error(ToolError("forbidden", "Upload transport is unavailable."), status)
    token = authenticate(request)
    if token:
        try:
            admit(request, token)
        except ToolError as error:
            return _json_error(error, 429)
    if token is None:
        return JsonResponse(
            {"error": {"code": "unauthorized", "message": "Valid MCP bearer token required."}}, status=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not token.can_write or not option("WRITES_ENABLED"):
        return _json_error(ToolError("forbidden", "A write-capable token is required."), 403)
    return _upload(request, "mcp:%s" % token.pk)
