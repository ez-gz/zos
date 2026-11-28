import contextlib
import json

import mcp_types as types
from mcp.server.lowlevel.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from psycopg import DataError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from .caller import CallerVerificationError, verify_mcp_caller
from .schema import SCHEMAS, validate

DESCRIPTIONS = {
    "list": "List hosted apps with metadata, file counts and owner URLs.",
    "get": "Get app metadata and file list, or one file by path (UTF-8 text or base64 for binary).",
    "write": (
        "Create or update a sandboxed app. Serve index.html as the entry point. Upsert changed files "
        "and remove delete_paths atomically. Relative classic JS, CSS and images can be packaged with HTML. "
        "Apps use the injected zos.db.get/put/delete/query/subscribe SDK. Return the owner URL."
    ),
    "delete": "Permanently delete the named app, all its files and all its documents.",
    "data_get": "Get a JSON document by app, collection and id, or null if absent.",
    "data_query": "Query documents in ID order. where uses exact top-level field equality. Pass the returned cursor for the next page.",
    "data_put": "Set a JSON object, or shallow-merge its top-level fields with merge=true. Return the saved document.",
    "data_delete": "Delete one document by app, collection and id.",
}
READ = {"list", "get", "data_get", "data_query"}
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


async def dispatch(store, secret, params):
    name, args = params.name, dict(params.arguments or {})
    try:
        caller = verify_mcp_caller(params.meta, secret=secret, tool=name, args=args)
        if not caller or caller.client_name.casefold() == "owner":
            raise CallerVerificationError("Signed non-owner caller required")
        validate(name, args)
        if name.startswith("data_"):
            data = await store.document(args["name"], name.removeprefix("data_"), args)
        else:
            data = await getattr(store, name)(**args)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]
        )
    except (ValueError, KeyError, RecursionError, DataError) as exc:
        error = "Invalid JSON value" if isinstance(exc, (DataError, RecursionError)) else str(exc)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=error)], is_error=True
        )


def create_mcp_app(store, *, module_secret, mcp_path="/mcp"):
    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=TOOLS)

    async def call_tool(ctx, params):
        return await dispatch(store, module_secret, params)

    server = Server("zos-apps", version="0.1.0", on_list_tools=list_tools, on_call_tool=call_tool)
    manager = StreamableHTTPSessionManager(
        app=server,
        json_response=True,
        stateless=True,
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
