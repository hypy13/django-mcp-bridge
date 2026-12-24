# Deployment and operations

## Start with read access

The UI and MCP endpoint default to disabled. Expose the MCP mount through an ASGI server with lifespan enabled. Set Django's allowed hosts, use HTTPS, and configure trusted proxy headers only at the deployment boundary. Restrict the administration interface separately. Allow only the browser origins that require access. Standard bearer clients can omit Origin.

The following settings illustrate a small reporting deployment. Replace labels, prices and limits with values for the project.

```python
MCP_BRIDGE = {
    "MCP_ENABLED": True,
    "UI_ENABLED": True,
    "MCP_PUBLIC_URL": "https://admin.example.org/mcp",
    "ACCESS_PERMISSION": "shop.view_order",
    "ALLOWED_MODELS": ["shop.order", "shop.product"],
    "ALLOWED_FIELDS": {"shop.order": ["id", "amount", "placed", "completed"]},
    "USER_REQUESTS_PER_MINUTE": 120,
    "TOKEN_REQUESTS_PER_MINUTE": 60,
    "MAX_CONCURRENT_TOOLS": 4,
    "MAX_CONCURRENT_CHATS": 2,
    "REPORT_MAX_QUERIES": 150,
    "REPORT_TIMEOUT_SECONDS": 10,
}
```

The effective model scope intersects the deployment list, token scope and selected admin site's permissions. An empty model list grants no model access. With a model list, project tools must specify their model. For each model in `ALLOWED_FIELDS`, include permitted concrete names, admin display names and any required filter parameters. Include both a relation and its ID attribute when using a foreign key. Other models retain their existing field policy. Exclusions take precedence. Record IDs and admin URLs remain part of the response. Examine custom display methods, string representations, relationship labels and project adapters before enabling a model. They can compute values from other fields. A tenant-aware admin must receive trusted context through `PREPARE_AGENT_REQUEST` and filter its queryset accordingly.

## Client authentication

Create a separate expiring token for each integration under **MCP & Chat**. Use a dedicated staff account with the smallest appropriate model permissions. Store the bearer value in the client's secret store and revoke unused tokens. A Python SDK client can supply the header directly.

```python
import os
from httpx2 import AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

async def list_models():
    headers = {"Authorization": "Bearer " + os.environ["SHOP_MCP_TOKEN"]}
    async with AsyncClient(headers=headers) as http:
        async with streamable_http_client("https://admin.example.org/mcp", http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("admin_list_models", {})
                if result.is_error:
                    raise RuntimeError(result.structured_content["error"]["message"])
                return result.structured_content["models"]
```

### OAuth clients

This package implements private bearer authentication. A client requiring OAuth discovery needs a separate OAuth-enabled MCP gateway or a project-specific integration. Publish protected resource metadata at the gateway, including the authorization server and resource identifier. Return the metadata URL in the Bearer challenge. Validate the issuer, intended resource, expiration and scopes there. Map the authenticated principal to a dedicated, scoped downstream identity and keep the private endpoint reachable only by that gateway. Never pass an upstream token through as the Django token or collapse users into a shared privileged account. Coordinate revocation in both systems. Follow the [MCP authorization specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization).

## Enabling writes

```python
MCP_BRIDGE.update({
    "WRITES_ENABLED": True,
    "CHAT_WRITES_ENABLED": False,
    "WRITE_OPERATIONS": ["admin_save_record"],
    "APPROVAL_REQUIRED_OPERATIONS": ["admin_save_record"],
    "REVIEW_FIELDS": {"shop.product": ["stock", "threshold"]},
})
```

Issue a write-capable token limited to the product model and approved operations. Require UI access for the reviewer. The signed-in token owner reviews the change. A separate second approver is outside this workflow. MCP clients must submit the original inputs and preview ID again after approval. Chat approval applies the change directly.

Only the admin review page can show the selected before and after values for built-in parent forms and bulk edits. Values are encrypted using the Django key and removed on decision or completion. New records have no previous value. Sensitive names, password widgets, file, JSON and relationship fields are excluded. Inline summaries show affected fields. Reject ambiguous previews. For complex operations use a project adapter with a useful, non-sensitive summary. The summary is also returned to the model and can persist in receipts.

## Limits and failure handling

Limits default to disabled unless a default is listed. Use positive integers. Changes require a worker restart.

| Option | Behavior |
| --- | --- |
| USER_REQUESTS_PER_MINUTE | Fixed minute window across authenticated MCP traffic, chat, uploads, reviews and result endpoints |
| TOKEN_REQUESTS_PER_MINUTE | Additional fixed window for bearer traffic, including discovery |
| MAX_CONCURRENT_TOOLS, MAX_CONCURRENT_CHATS | Separate database-backed slots per user. A chat may also occupy a tool slot |
| LEASE_SECONDS | Abandoned slots expire after 600 seconds by default. Set above the maximum worker lifetime for one request |
| REPORT_MAX_QUERIES | SQL statement budget per list, related list, aggregate or saved report call, including each export page |
| REPORT_TIMEOUT_SECONDS | Elapsed time checked around SQL calls. Configure database statement timeouts to interrupt a running query |
| CHAT_PROVIDER_TIMEOUT | Socket timeout, 60 seconds by default |

Use a shared cache with atomic add and increment for multi-worker rate enforcement. Local-memory caches count separately in each process. Limit unauthenticated traffic and request body size at the proxy. Size a writable temporary directory for CSV exports. Results over 1 MiB spill to disk while the server checks completeness before sending the first byte.

Retry a 429 after the indicated delay. For a busy conversation or slot wait until the previous request finishes. Correct invalid input using the error path, rule and expected bounds. For uncertain write outcomes query `admin_operation_status` with the preview ID. Never automatically replay a mutation. Provider streaming retries once without streaming on HTTP 400 or 422. Other provider errors are returned to the caller.

## Provider budgets

```python
MCP_BRIDGE.update({
    "CHAT_TOKEN_LIMIT": 500000,
    "CHAT_SPEND_LIMIT_MICROS": 5000000,
    "CHAT_TOKEN_PRICE_MICROS": 10,
    "CHAT_MAX_COMPLETION_TOKENS": 1024,
    "CHAT_PROMPT_OVERHEAD": 2048,
    "ENFORCE_PERSONAL_BUDGET": True,
})
```

These are cumulative per-user admission limits. One million micros represents one currency unit. Use an upper bound for the most expensive input or output token across allowed models. A spending limit requires a price. Spend accounting starts when enabled. Existing reported tokens count against the token limit. Personal budgets are user-editable. When enforced, a missing personal budget blocks provider requests until set.

The server atomically reserves one token per serialized request byte plus prompt overhead (default 1,024) and maximum completion tokens (default 2,048). Each attempt counts, including routing and fallback. A smaller configured output cap wins. Budgeted providers must honor `max_completion_tokens`. The server reconciles to returned usage and conservatively retains reservations for unknown usage, errors or disconnects. Direct reports can still run without provider requests. Monitor the provider's own billing limit for absolute invoice control. Hidden provider prompts, tokenizer behavior, unreported charges and non-token fees can differ from estimates.

## Monitoring

`ToolAudit` records a trace ID, duration in milliseconds, outcome, channel, tool and timestamp. Chat tool calls share the turn ID. Enable INFO logging for `django_mcp_bridge.chat` to correlate routing, provider and turn timings. Avoid logging request bodies or credentials. Provider HTTP error bodies are discarded.

Schedule `python manage.py cleanup_mcp_bridge` daily. History defaults to 30 days and audit retention to 90 days. The cleanup removes expired tokens, leases, previews, uploads and saved queries. It preserves cumulative usage. Investigate long-running receipts using the project's business database before attempting another write.

## Requiring tool results in chat

Set `CHAT_REQUIRE_TOOL_RESULT=True` for report-oriented deployments. For each non-greeting request the server ignores direct routing answers, requests a tool call with `tool_choice="required"` and withholds answer text until at least one dispatched tool succeeds in that turn. Loading a skill, requesting more tools and receiving a tool error do not qualify. If the provider responds without a successful call, chat reports `no_tool_result`. A model must support required tool selection. The default is off to preserve conversational follow-ups.

A successful call can still be irrelevant or incomplete. Use Table mode for exact rows, check filters and pagination, and independently verify important decisions.
