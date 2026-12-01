import contextlib
import json
import logging

import mcp_types as types
from mcp.server.lowlevel.server import NotificationOptions, Server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from psycopg import DataError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import manifest
from .caller import CallerVerificationError, verify_mcp_caller
from .schema import SCHEMAS, validate

logger = logging.getLogger(__name__)

DESCRIPTIONS = {
    "list": (
        "List hosted apps with metadata, file counts and owner URLs. "
        "Call apps_describe(name) to inspect an app's manifest, collection schemas, and declared action tools."
    ),
    "get": (
        "Get app metadata and file list, or one file by path (UTF-8 text or base64 for binary). "
        "Call apps_describe(name) to inspect an app's manifest, collection schemas, and declared actions."
    ),
    "describe": (
        "Inspect an app's zos-app.json manifest (collections, schemas, declared actions), "
        "collection document counts, and owner URL."
    ),
    "write": (
        "Create or update a sandboxed app. Serve index.html as the entry point and include zos-app.json "
        "to declare collection schemas and typed MCP action tools. Upsert changed files and remove "
        "delete_paths atomically. Relative classic JS, CSS and images can be packaged with HTML. "
        "Apps use the injected zos.db.get/put/delete/query/subscribe SDK. Return the owner URL."
    ),
    "delete": "Permanently delete the named app, all its files and all its documents.",
    "data_get": "Get a JSON document by app, collection and id, or null if absent.",
    "data_query": "Query documents in ID order. where uses exact top-level field equality. Pass the returned cursor for the next page.",
    "data_put": "Set a JSON object, or shallow-merge its top-level fields with merge=true. Return the saved document.",
    "data_delete": "Delete one document by app, collection and id.",
}
READ = {"list", "get", "describe", "data_get", "data_query"}
TOOLS = [
    types.Tool(
        name=n,
        description=desc,
        input_schema=SCHEMAS[n],
        annotations=types.ToolAnnotations(
            read_only_hint=n in READ,
            destructive_hint=n in {"delete", "data_delete"},
            open_world_hint=False,
        ),
    )
    for n, desc in DESCRIPTIONS.items()
]


class _AppsMCPServer(Server):
    """Low-level MCP Server advertising tools.listChanged = True."""

    def create_initialization_options(
        self,
        notification_options=None,
        experimental_capabilities=None,
        extensions=None,
    ):
        return super().create_initialization_options(
            notification_options=notification_options or NotificationOptions(tools_changed=True),
            experimental_capabilities=experimental_capabilities,
            extensions=extensions,
        )


async def dispatch(store, secret, params):
    name, args = params.name, dict(params.arguments or {})
    try:
        caller = verify_mcp_caller(params.meta, secret=secret, tool=name, args=args)
        if not caller or caller.client_name.casefold() == "owner":
            raise CallerVerificationError("Signed non-owner caller required")
        if name in DESCRIPTIONS:
            validate(name, args)
            if name.startswith("data_"):
                data = await store.document(args["name"], name.removeprefix("data_"), args)
            else:
                data = await getattr(store, name)(**args)
        else:
            resolved = await store.resolve_action(name)
            if resolved is None:
                raise ValueError("Unknown operation")
            app_slug, action = resolved
            method, store_args, doc_id = manifest.build_store_operation(action, args)
            raw_result = await store.document(app_slug, method, store_args)
            if action["op"] in ("put", "merge"):
                data = {"id": doc_id, "doc": raw_result}
            else:
                data = raw_result
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]
        )
    except (ValueError, KeyError, RecursionError, DataError) as exc:
        error = "Invalid JSON value" if isinstance(exc, (DataError, RecursionError)) else str(exc)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=error)], is_error=True
        )


def create_mcp_app(store, *, module_secret, mcp_path="/mcp"):
    active_connections = set()

    async def broadcast_tools_changed():
        for conn in list(active_connections):
            try:
                await conn.send_tool_list_changed()
            except Exception as exc:
                logger.debug("Skipping tools/list_changed on closed session: %s", exc)
                active_connections.discard(conn)

    store.add_tools_changed_listener(broadcast_tools_changed)

    async def list_tools(ctx, params):
        dynamic_tools = await store.list_action_tools()
        return types.ListToolsResult(tools=[*TOOLS, *dynamic_tools])

    async def call_tool(ctx, params):
        return await dispatch(store, module_secret, params)

    async def on_initialized(rctx, params):
        conn = rctx.session._connection
        active_connections.add(conn)
        conn.exit_stack.callback(active_connections.discard, conn)

    server = _AppsMCPServer(
        "zos-apps",
        version="0.2.0",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    server.add_notification_handler(
        "notifications/initialized",
        types.NotificationParams,
        on_initialized,
    )
    manager = StreamableHTTPSessionManager(
        app=server,
        json_response=False,
        stateless=False,
        security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    async def health(request):
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[
            Route("/healthz", health),
            Route(mcp_path, StreamableHTTPASGIApp(manager), methods=["GET", "POST", "DELETE"]),
        ],
        lifespan=lifespan,
    )
