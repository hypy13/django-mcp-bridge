"""Explicit Streamable HTTP mount for the Django ASGI application."""
from io import BytesIO
import json

from asgiref.sync import ThreadSensitiveContext, sync_to_async
from django.core.exceptions import DisallowedHost
from django.core.handlers.asgi import ASGIRequest
from django.db import connections
from mcp.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
from starlette.responses import Response

from .conf import option
from .limits import admit
from .tools import ToolError
from .service import INPUT_LIMIT, authenticate, tool_call, tool_catalog, transport_status

_IDENTITY = "django_mcp_bridge.identity"


def _identity(scope):
    request = ASGIRequest(scope, BytesIO())
    try:
        status = transport_status(request)
        token = None if status else authenticate(request)
        if token:
            admit(request, token)
        return status, request, token
    except ToolError as error:
        if error.code != "rate_limited":
            raise
        request.mcp_retry_after = error.details["retry_after"]
        return 429, request, None
    except DisallowedHost:
        return 400, request, None


async def _list_tools(ctx, _params):
    request, token = ctx.request.scope[_IDENTITY]
    tools = await sync_to_async(tool_catalog)(request, token)
    return ListToolsResult(tools=[Tool(**tool) for tool in tools])


async def _call_tool(ctx, params):
    request, token = ctx.request.scope[_IDENTITY]
    try:
        data = await sync_to_async(tool_call)(request, params.name, params.arguments or {}, token)
        is_error = False
    except ToolError as error:
        data = {"error": error.as_dict()}
        is_error = True
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
        structured_content=data if isinstance(data, dict) else {"result": data},
        is_error=is_error,
    )


def mount_mcp(django_application):
    if not option("MCP_ENABLED"):
        return django_application

    path = option("MCP_PATH")
    server = Server("django-mcp-bridge", on_list_tools=_list_tools, on_call_tool=_call_tool)
    mcp_application = server.streamable_http_app(
        streamable_http_path=path, json_response=True, stateless_http=True,
        max_request_body_size=INPUT_LIMIT + 8192,
        # The wrapper below applies Django's host policy and the plugin's origin policy.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    async def application(scope, receive, send):
        if scope["type"] == "lifespan":
            return await mcp_application(scope, receive, send)
        if scope["type"] != "http" or scope["path"] != scope.get("root_path", "") + path:
            return await django_application(scope, receive, send)
        async with ThreadSensitiveContext():
            try:
                status, request, token = await sync_to_async(_identity)(scope)
                if status:
                    headers = {"Retry-After": str(request.mcp_retry_after)} if status == 429 else {}
                    return await Response(status_code=status, headers=headers)(scope, receive, send)
                if token is None:
                    return await Response(
                        "Valid MCP bearer token required.", status_code=401,
                        headers={"WWW-Authenticate": "Bearer"},
                    )(scope, receive, send)
                await mcp_application({**scope, _IDENTITY: (request, token)}, receive, send)
            finally:
                await sync_to_async(connections.close_all)()

    return application
