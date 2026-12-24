# Django MCP Bridge — MCP server and AI chat for Django admin

[![Tests](https://github.com/hypy13/django-mcp-bridge/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/hypy13/django-mcp-bridge/actions/workflows/test.yml)
[![MIT license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Django MCP Bridge (`django-mcp-bridge`) connects AI agents to Django admin through
the Model Context Protocol (MCP). Turn registered Django admin models into tools
that MCP clients can query and use for reporting. Staff can also use those tools
from a built-in AI chat page. The plugin works with Django's built-in admin and
supports Django Daisy and Django Unfold as optional themes.

- **MCP server for Django admin.** Connect external agents over Streamable HTTP
  with expiring bearer tokens. Tools use the token owner's Django admin permissions.
- **AI chat and reporting.** Chat with a configured OpenAI-compatible provider,
  browse records, and generate tables, charts, or CSV exports in Django admin.
- **Custom Django MCP tools.** Register project-defined tools and opt in to
  write operations with previews and configurable approval requirements.

Start with the [example shop](examples/README.md) or follow the setup below.
See the [operations guide](docs/operations.md), [tool and adapter reference](docs/tools.md),
[agent evaluations](evaluations/README.md), and [compatibility policy](CONTRIBUTING.md).

## Admin preview

The example shop runs with synthetic orders. These screenshots use Django Daisy
and a simulated chat provider. Django computes the totals from the orders
visible to the reporter.

![Order value by category in Django admin chat](docs/screenshots/chart.png)

<details>
<summary>Browse orders and manage MCP access</summary>

![Chat displaying the six orders visible to the reporter](docs/screenshots/orders.png)

![MCP connection settings and token controls](docs/screenshots/tokens.png)

</details>

## Install Django MCP Bridge

Requires Python 3.12 or newer and Django 5.2 through 6.1.

Run this from the plugin's source checkout.

```sh
python -m pip install .
# Optional admin theme extras:
# python -m pip install ".[django-daisy]"
# python -m pip install ".[unfold]"
```

The distribution name is `django-mcp-bridge`. Use `django_mcp_bridge` in Python
imports and Django settings.

## Configure Django admin and mount the MCP server

Add `django_mcp_bridge` to `INSTALLED_APPS`. Include the plugin URLs **before** the admin catch-all. The UI automatically detects `django_daisy`, `unfold`, or default Django Admin from `INSTALLED_APPS` (override with `MCP_BRIDGE["ADMIN_THEME"]` set to `"daisy"`, `"unfold"`, or `"django"`). If you use Django Daisy, you can also enable the sidebar navigation link in `DAISY_SETTINGS`:

```python
# urls.py
urlpatterns = [
    path("admin/mcp/", include("django_mcp_bridge.urls")),
    path("admin/", admin.site.urls),
]
```

```python
# settings.py
# Optional for projects using Django Daisy.
# DAISY_SETTINGS["ADMIN_LINKS"] = ["django_mcp_bridge.views.navigation_link"]
MCP_BRIDGE = {
    "UI_ENABLED": True,
    "MCP_ENABLED": True,
    "MCP_PUBLIC_URL": "https://admin.example.com/mcp",
    "ALLOWED_MODELS": ["auth.group"],  # Replace with your approved models.
}
```

Run `python manage.py migrate` from your Django project after adding the app.
Mount the MCP endpoint in your ASGI entry point after creating the Django application.

```python
django_application = get_asgi_application()

from django_mcp_bridge.asgi import mount_mcp

application = mount_mcp(django_application)
```

Use an ASGI server for the MCP endpoint. The admin UI, chat, and token management also work through Django's WSGI application. Open **MCP & Chat** in the admin to create an expiring token and copy the client settings. Use a Streamable HTTP client that accepts a custom `Authorization: Bearer` header. Clients that require OAuth discovery need a different authentication integration. The default endpoint is `/mcp`. If you set `MCP_PATH`, keep `MCP_PUBLIC_URL` in sync.

Use Django's normal `ALLOWED_HOSTS` and HTTPS configuration. Requests with an Origin header require an exact match in `MCP_ALLOWED_ORIGINS`. The endpoint and UI both default to disabled. To disable either, turn off its setting and restart the application. Existing tokens can be revoked from the UI.

## Tools and permissions

The catalog covers models registered on the selected admin site, subject to the signed-in staff user's model, object, and queryset permissions. Set `ADMIN_SITE` to the dotted path of another site, `ACCESS_PERMISSION` to a Django permission required for both channels, `EXCLUDED_MODELS` to model labels, or `EXCLUDED_FIELDS` to a mapping of model labels to field names. Review exposed fields before enabling chat or issuing tokens. Custom admin pages and workflows that render intermediate forms can use project adapters.

The MCP transport uses a Django request with the token owner as its user. Set `PREPARE_AGENT_REQUEST` to a trusted callable if your admins rely on additional request context, such as a tenant selected by the host. The callable runs after authentication and before authorization. Browser chat already runs through the project’s Django middleware.

Set `WRITES_ENABLED` to permit write-capable tokens. Set `CHAT_WRITES_ENABLED` separately to permit writes from signed-in chat users. Optionally set `WRITE_OPERATIONS` to the list of built-in and project write operation names you want to allow. Enable individual immediate Django admin actions with `ENABLED_ACTIONS`, using names like `catalog.product.mark_products_active`. Use the typed project adapter contract for actions that render a confirmation form or handle custom request state. Standard delete uses Django's deletion permissions and collector.

Call `admin_describe_model` and `admin_describe_write` for inputs. In preview and commit, pass the same operation name and input object. Commits revalidate and use a one-time preview that expires after five minutes. The preview lists changes and affected IDs without echoing field values. Set `REVIEW_FIELDS` to show approved scalar fields privately on the admin review page. Reuse the same Django user and channel for both steps. For inline edits, key `inlines` by the prefix returned by `admin_describe_model`. For files, POST one multipart `file` to `/admin/mcp/agent/upload/` using the write-capable bearer token, then pass `{"upload_id": "..."}` as the form field. Chat users can stage a file from the UI. Uploads expire after 15 minutes and accept files up to 5 MiB. Configure the reverse proxy to cap request bodies as well.

### Read and reporting tools

- `admin_list_records` accepts optional `fields` with up to 20 concrete field
  names. For example, use
  `{"model":"auth.user","fields":["username","date_joined"],"limit":20}`.
  Omitting `fields` uses the admin's list display. Use the returned
  `next_offset` to fetch the next page.
- `admin_aggregate` computes `count`, `sum`, `avg`, `min`, or `max` over
  records visible through the active admin. Use a numeric `field` for
  metrics other than count. Omit `group_by` for one overall result, or use a
  concrete field, readable foreign key, or date field with `__year`,
  `__month`, `__week`, or `__day` in the active time zone. For example, use
  `{"model":"auth.user","group_by":"date_joined__month","metric":"count"}`.
  Both tools accept enabled admin search and allowlisted filters.
  Aggregation returns `columns`, `rows`, chart `labels` and `values`, and a
  `truncated` indicator. Set `limit` from 1 to 50 (default 24) and order by
  `value_desc`, `value_asc`, `label_asc`, or `label_desc`. Date buckets
  default to ascending label order and other groups to descending value.
  Admins with custom object permission hooks can use row-level reads.
  Aggregation returns a permission-support error for those admins.

### Relationships, batch reads, and typed actions

- Set `agent_relationships` on a `ModelAdmin`, or implement
  `get_agent_relationships(request)` for request-specific configuration. Use
  Django model field names, including reverse query names. The related model
  must be available on the same admin site. `admin_describe_model` lists the
  available relationships, field labels, filter parameters and supported
  choices, and named sort fields.
- Use `admin_list_related_records` with `model`, `id`, and `relationship`.
  Its search, filters, selected fields, sorting, and pagination apply to the
  target admin. Use `sort=["-name"]` with a name from `sort_fields` for named
  descending ordering. Both list tools return `next_offset`. Use
  `admin_get_records` to retrieve up to 50 explicit IDs and optional fields in
  one call. Missing and inaccessible IDs share the `unavailable_ids` result.
- Pass `metrics=[{"metric":"count"},{"metric":"sum","field":"quantity"}]` to
  `admin_aggregate` for several measures in one query. Value ordering and
  chart values use the first measure. The table includes all requested
  measures.
- Declare `AdminTool(model="app.model", writes=True, ...)` for a typed action
  bound to a registered model. The model binding gates tool availability. The
  permission callback and handler still own the domain permission checks.
  Use the public `get_admin` and `get_record` helpers to reuse admin scoping
  and record locking. Have the handler build a `WritePlan` and call the
  project's service function from its apply callback.

### Project-defined tools

Tools are available from `django_mcp_bridge.tools`, including `ToolContext` and
`ToolDispatcher` for callers that supply an active admin site and an
authenticated Django request.

Expose a module-level `AdminTool` from the Django project and list its dotted path in `PROJECT_TOOLS`. For example:

```python
from django_mcp_bridge.tools import AdminTool

def current_site(context, arguments):
    return {"site": context.site.name}

site_info = AdminTool(
    name="site_info",
    model="auth.group",  # Explicit binding for the scoped example above.
    description="Identify the connected project.",
    input_schema={"type": "object", "additionalProperties": False},
    handler=current_site,
    output_schema={"type": "object", "properties": {"site": {"type": "string"}}, "required": ["site"]},
    annotations={"read_only_hint": True, "open_world_hint": False},
    permission=lambda context: context.site.has_permission(context.request),
)
```

Set `writes=True` for a write adapter. Its handler accepts `(context, arguments, lock=False)` and returns a `WritePlan` with a safe summary, JSON-serializable state, apply callback, and database alias. It must recheck target permissions on every call and lock the rows it will mutate when `lock=True`. The apply callback runs inside that database's transaction. Use `transaction.on_commit` for external side effects from custom hooks. Storage writes and remote side effects cannot be rolled back by a database transaction.

## Chat and retention

Under **MCP & Chat → Settings → Chat**, choose a saved model or use **Add chat model** to define one with a public HTTPS provider URL, model ID, API token, and optional **Extra request parameters** JSON (for example `{"reasoning_effort": "none"}` for models that require it). The add popup selects the new model. Click **Save chat settings** to activate it. If you already have personal settings, **Saved personal settings** lets you keep using them. Provider tokens are encrypted using Django's `SECRET_KEY`. Retain the previous key in `SECRET_KEY_FALLBACKS` during rotation until you have re-entered and saved the tokens.

The admin chat streams replies from providers that support OpenAI-compatible Chat Completions streaming. It works on WSGI and ASGI. A WSGI stream occupies a request slot until the turn ends. With Gunicorn, use a worker configuration that can serve concurrent requests, and configure any reverse proxy to forward the chat response as it arrives. The chat sends `X-Accel-Buffering: no` for Nginx.

Set `MCP_BRIDGE["CHAT_PROVIDER_TIMEOUT"]` to a positive integer in seconds (default: 60). It sets the provider socket timeout for saved models, including prompt analysis. A stream can run longer than this as long as the socket keeps receiving data. Provider error logs include the elapsed time and whether the failure happened before headers, while reading the stream, or while reading a regular response body.

Set a personal token budget to show used and remaining tokens in the usage bar. Counts come from provider responses across chat turns and tool calls. The migration imports reported totals still present in chat history. Deleting or expiring conversations after migration preserves the usage count. By default this budget is informational. The [operations guide](docs/operations.md) explains how to enforce per-user token and spend limits.

For reporting deployments, enable `CHAT_REQUIRE_TOOL_RESULT` to withhold unverified replies until a tool succeeds. This option requires provider support for required tool selection. See [controls and limitations](docs/operations.md#requiring-tool-results-in-chat).

### Direct tables and charts

The built-in chat can display results from registered Django admin models without project tools. With `CHAT_TOOL_PIPELINE` (default `True`), simple greetings answer without loading tool schemas, and substantive prompts run a lightweight routing step over compact tool, skill, and model summaries so only the needed tool schemas and skill instructions are sent to the answer stage (with `admin_request_tools` available as a fallback). Set `CHAT_TOOL_PIPELINE` to `False` to send the full non-write tool catalog on the first round and load write tools on demand via `admin_enable_write_tools`.

With `CHAT_DIRECT_BUILTIN_TOOLS` (default `True`), choose a response mode beside **Send**. The selection applies to each message until you change it or reload the page.

- **Table** is the default. With `CHAT_TOOL_PIPELINE` enabled, an exact `list <model label>` or `list <app.model>` command uses the admin's default ordering without calling the chat provider. For other reports, the AI builds a query with `admin_list_records` or `admin_aggregate`, and chat displays the result directly without sending the retrieved rows to the provider. Aggregate cards also provide chart views. When you ask for a chart, the provider can choose the initial view using `default_view`. Later turns receive a short placeholder for the result card.
- **AI analysis** sends the retrieved rows to the configured provider for interpretation and displays its answer in chat. This uses additional provider tokens.

Set `CHAT_DIRECT_BUILTIN_TOOLS` to `False` to hide the selector and send built-in query results to the provider for its reply. The selector applies to built-in lists and aggregates. Configured project tools use their own direct-result settings.

Use the Table, Bar, Line, and Donut controls on a result card to change views in the browser. Donut is available for nonnegative series with a positive total. Previous and Next fetch live pages for record lists. Export CSV re-runs tabular queries with current permissions, using the supported pagination range for record lists and the selected group limit for aggregate reports. These controls use zero provider tokens. Saved queries expire according to `HISTORY_DAYS` and are deleted with their conversation or by `cleanup_mcp_bridge`.

For read-only project tools that return a complete answer as a table, list their tool names in `MCP_BRIDGE["CHAT_DIRECT_RESULT_TOOLS"]`. The handler returns an object with a string `title`, a list of 1–20 string `columns`, and up to 100 `rows`. Each row is a list of JSON scalar cells in column order. An optional string `note` can describe an empty result or give pagination details.

A project direct tool can also return a `chart` with up to 50 labels and numeric values, and optional `default_view` of `bar`, `line`, `donut`, or `table`. Include `columns` and `rows` alongside the chart to offer both views, or omit them for a chart-only card. Tool handlers apply the caller's permissions and queryset scope. External MCP clients receive structured tool results. Existing fenced chart blocks remain supported in chat.

Chat sends conversation content and selected tool results to the configured provider. Visible messages and tool summaries are stored per staff user. Configure `HISTORY_DAYS` for transcript retention, `TOKEN_DAYS` for MCP bearer token expiry, and `AUDIT_DAYS` for audit retention. Schedule `python manage.py cleanup_mcp_bridge` to remove expired records. The defaults are 30, 30, and 90 days respectively.

### Chat skills

After installation, `python manage.py migrate` installs three skills for the built-in admin chat:

- `chart-data` for charts and trends.
- `summarize-records` for summaries and comparisons.
- `review-record-history` for investigating changes to a record.

Type `/` at the start of the chat prompt to see installed skills. Keep typing to filter the list, then select a skill with the arrow keys and Enter or with a click. Add your request after the command and send it to use that skill for the current turn.

`/chart-data` accepts ordinary reporting requests, such as `/chart-data weekly registrations`. The chat provider selects the model, filters, and grouping for `admin_aggregate`. When the legacy `admin_user_registrations` tool is available, the exact command `/chart-data users` charts up to 24 visible registration dates with zero provider calls in Table mode.

With `UI_ENABLED`, open **Chat skills** under **Django MCP Bridge** in Django admin to edit a default or add a custom skill. Django model permissions control access to this page. Saved changes apply to the next chat turn.

Deployment operators can also install trusted Markdown instructions from the command line. Pass a local `SKILL.md` file or its containing directory to the management command. A file with the same skill name updates the installed instructions.

```sh
python manage.py migrate
python manage.py mcp_bridge_skills list
python manage.py mcp_bridge_skills install ./skills/chart-data/SKILL.md
python manage.py mcp_bridge_skills remove chart-data
```

A skill file starts with YAML front matter containing a `name` and a `description` (and optional `load_mode`: `default` or `explicit`), followed by a Markdown body.

```markdown
---
name: chart-data
description: Use when asked to chart user registrations by date joined.
load_mode: default
---

Use the deployment's registration counts tool if available. Group counts by
joining date and use the returned date/count pairs to draw the chart. Ask for
a date range if the requested range would produce too many points.
```

Each skill has a loading mode (`load_mode`):

- **`default`** (`Load by default`): Advertised to the prompt-analysis stage and `admin_load_chat_skill` so the model can load it automatically when relevant, and also invocable via `/skill-name`.
- **`explicit`** (`Explicit /command only`): Never advertised or auto-loaded by the model; only loaded when an admin explicitly invokes `/skill-name` in the chat view. Pass `--explicit` to `mcp_bridge_skills install` or set `load_mode: explicit` in `SKILL.md` front matter.

When you use a slash command, the selected skill's instructions are sent directly for that turn. Write a description that says when to use the skill, and keep credentials and private data out of both the description and body.

Skills guide the model's use of tools already available to the chat. Supporting files and scripts are outside the installer’s scope. Add project tools through `PROJECT_TOOLS` when a workflow needs new capabilities. Calls still go through the chat user's admin permissions.

## Agent scopes, review, and reusable queries

Run `python manage.py migrate` when upgrading the plugin. Existing bearer
tokens keep their access until revoked or expired.

- Under **MCP & Chat**, expand **Restrict token access** when creating a bearer
  token. Enter comma-separated accessible models, writable models, and write
  operation names. Blank fields use the deployment's limits. From Python,
  `issue_token()` accepts the corresponding `allowed_models`,
  `writable_models`, and `write_operations` arguments, where an empty list
  grants none. A token's settings intersect with Django permissions and
  deployment settings. A model-scoped token can call a project tool only if
  the tool declares its target model. Project tools that also access other
  models must check the context scope for those models.
- Set `APPROVAL_REQUIRED_OPERATIONS` to the operation names that the token
  owner or chat user must approve in the admin. An MCP preview returns an
  `awaiting_review` status and a `review_url`. The token owner signs in and
  approves it. The client then commits the same inputs and preview ID before
  the five-minute expiry. In chat, the review card opens a page where the user
  can approve and apply the exact preview. Chat inputs are encrypted while
  awaiting approval. The review shows the adapter's safe summary. For
  example, enable approval for `catalog_adjust_stock` and restrict the
  inventory token's write operations to that action.
- `admin_operation_status` accepts the preview ID as `receipt_id`. It
  returns the status and safe result metadata for the original channel.
  Set `WritePlan(receipt=...)` on a project action to select JSON-safe
  metadata from the apply result. A queued action can include a job reference
  and implement `AdminTool(receipt_status=...)` to return live job status
  using the caller's context. The project supplies the queue and its access
  checks. When receipt and business data use different databases, a process
  interruption between the commits can leave a receipt in `running`.
- Bearer clients can call `admin_save_query` with a list, related-list, or
  aggregate tool name and its inputs. Use `admin_run_saved_query` with the
  returned ID, or fetch the returned CSV URL with the same bearer token. Each
  run reapplies live permissions. List exports start at the first page and
  return HTTP 422 if the pagination limit prevents a complete export. Aggregate exports also reject truncated groups. Saved queries expire after
  `HISTORY_DAYS`.
