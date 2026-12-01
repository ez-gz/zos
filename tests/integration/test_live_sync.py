"""Integration tests for live CLI -> server synchronization via Postgres LISTEN/NOTIFY."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

import httpx2
import mcp_types as types
import psycopg
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send
from typer.testing import CliRunner

from tests.conftest import get_test_database_url
from tests.e2e.helpers import free_port, run_asgi_server
from zos.admin_service import AdminService
from zos.app import create_app
from zos.cli import app as cli_app
from zos.config import Settings
from zos.db.queries import create_remote_upstream, init_principal_and_space
from zos.sync import CHANNEL_PROVIDERS, build_notify_payload, notify_change
from zos.vault import generate_secret_key

DIGEST = "c" * 64


def _build_fake_mcp_app(tool_name: str = "ping", *, expected_bearer: str | None = None) -> Starlette:
    mcp_server: Server[Any] = Server("fake-upstream")

    async def on_list_tools(rctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=tool_name,
                    description=f"Test tool {tool_name}",
                    input_schema={"type": "object", "properties": {}},
                )
            ]
        )

    async def on_call_tool(rctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"pong:{params.name}")],
        )

    mcp_server.add_request_handler("tools/list", types.ListToolsRequest, on_list_tools)
    mcp_server.add_request_handler("tools/call", types.CallToolRequest, on_call_tool)

    sm = StreamableHTTPSessionManager(
        app=mcp_server,
        json_response=True,
        stateless=True,
        security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    inner_asgi: ASGIApp = StreamableHTTPASGIApp(sm)

    class _BearerCheck:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if expected_bearer is not None and scope["type"] == "http":
                headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
                if headers.get("authorization") != f"Bearer {expected_bearer}":
                    resp = JSONResponse({"error": "unauthorized"}, status_code=401)
                    await resp(scope, receive, send)
                    return
            await self.app(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        async with sm.run():
            yield

    app = Starlette(
        routes=[Route("/healthz", lambda _req: PlainTextResponse("ok"))],
        lifespan=lifespan,
    )
    app.mount("/mcp", _BearerCheck(inner_asgi))
    return app


def _write_module_manifest(modules_dir: Path, slug: str = "echo") -> None:
    modules_dir.mkdir(parents=True, exist_ok=True)
    (modules_dir / f"{slug}.toml").write_text(
        f"""
manifest_version = 2
slug = "{slug}"
name = "Echo Module"
version = "0.1.0"
description = "Test echo module"

[runtime]
kind = "container"
image = "ghcr.io/example/{slug}@sha256:{DIGEST}"
mcp_port = 8081
mcp_path = "/mcp"

[storage]
postgres = false

[network]
egress = false

[tiers]
default = "read"
""",
        encoding="utf-8",
    )


async def _wait_until(predicate: Any, *, timeout_s: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        val = predicate()
        if asyncio.iscoroutine(val):
            val = await val
        if val:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"Condition not satisfied within {timeout_s}s")


async def test_notify_payload_strict_shape_never_leaks_secrets(
    db_pool: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NOTIFY payloads carry strictly {kind, slug, action} — never tokens, URLs, or secrets."""
    db_url = get_test_database_url()
    secret_key = generate_secret_key()
    await init_principal_and_space(db_pool, principal_slug="owner")

    payload = json.loads(build_notify_payload(kind="provider", slug="MyMod", action="set_token"))
    assert set(payload.keys()) == {"kind", "slug", "action"}
    assert payload == {"kind": "provider", "slug": "mymod", "action": "set_token"}

    with pytest.raises(ValueError):
        build_notify_payload(kind="invalid", slug="x", action="add")  # type: ignore[arg-type]

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("ZOS_SECRET_KEY", secret_key)

    captured: list[str] = []
    ready = asyncio.Event()
    stop = asyncio.Event()

    async def _capture() -> None:
        async with await psycopg.AsyncConnection.connect(db_url, autocommit=True) as conn:
            await conn.execute(f"LISTEN {CHANNEL_PROVIDERS}")
            ready.set()
            while not stop.is_set():
                async for n in conn.notifies(timeout=0.1):
                    captured.append(n.payload)

    task = asyncio.create_task(_capture())
    await ready.wait()

    runner = CliRunner()
    secret_token = "pat_super_secret_never_in_notify_987654"
    try:
        res_add = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            ["upstream", "add", "myapi", "--url", "https://mcp.example.com/mcp", "--auth", "bearer"],
        )
        assert res_add.exit_code == 0, res_add.output

        res_tok = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            ["upstream", "set-token", "myapi"],
            input=f"{secret_token}\n",
        )
        assert res_tok.exit_code == 0, res_tok.output

        res_dev = await asyncio.to_thread(runner.invoke, cli_app, ["device", "add", "laptop"])
        assert res_dev.exit_code == 0, res_dev.output
        device_token = next(
            line.split("=", 1)[1].strip()
            for line in res_dev.output.splitlines()
            if line.startswith("token=")
        )

        res_rot = await asyncio.to_thread(runner.invoke, cli_app, ["device", "rotate", "laptop"])
        assert res_rot.exit_code == 0, res_rot.output
        rotated_token = next(
            line.split("=", 1)[1].strip()
            for line in res_rot.output.splitlines()
            if line.startswith("token=")
        )

        await _wait_until(lambda: len(captured) >= 4)
    finally:
        stop.set()
        await task

    assert len(captured) == 4
    parsed = [json.loads(p) for p in captured]
    for raw, obj in zip(captured, parsed, strict=True):
        assert set(obj.keys()) == {"kind", "slug", "action"}
        assert secret_token not in raw
        assert device_token not in raw
        assert rotated_token not in raw
        assert "https://mcp.example.com" not in raw

    assert parsed == [
        {"kind": "provider", "slug": "myapi", "action": "add"},
        {"kind": "provider", "slug": "myapi", "action": "set_token"},
        {"kind": "device", "slug": "laptop", "action": "add"},
        {"kind": "device", "slug": "laptop", "action": "rotate"},
    ]


async def test_cli_module_upstream_and_device_sync_live_without_restart(
    db_pool: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI mutations sync live into a running ZOS process and notify connected MCP clients."""
    db_url = get_test_database_url()
    secret_key = generate_secret_key()
    await init_principal_and_space(db_pool, principal_slug="owner")
    client_res = await AdminService(db_pool).register_bearer_client(name="live-sync-client")
    bearer_token = client_res["token"]

    modules_dir = tmp_path / "modules"
    _write_module_manifest(modules_dir, slug="echo")

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("ZOS_SECRET_KEY", secret_key)
    monkeypatch.setenv("ZOS_MODULES_CATALOG_DIR", str(modules_dir))
    monkeypatch.setenv("ZOS_MODULE_HOST", "manual")

    echo_port = free_port()
    auth_port = free_port()
    zos_port = free_port()
    secret_pat = "live-upstream-bearer-42"

    cfg = Settings(
        database_url=db_url,
        zos_base_url=f"http://127.0.0.1:{zos_port}",
        zos_secret_key=secret_key,
        modules_catalog_dir=modules_dir,
        module_host="manual",
    )
    zos_app = create_app(cfg, upstream_connect_timeout_s=5.0)
    runner = CliRunner()

    list_changed_events: list[int] = []

    async def _on_msg(msg: Any) -> None:
        if isinstance(msg, types.ToolListChangedNotification):
            list_changed_events.append(len(list_changed_events) + 1)

    async with (
        run_asgi_server(_build_fake_mcp_app("ping"), port=echo_port),
        run_asgi_server(_build_fake_mcp_app("secret_op", expected_bearer=secret_pat), port=auth_port),
        run_asgi_server(zos_app, port=zos_port),
    ):
        runtime = zos_app.state.zos

        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {bearer_token}"}) as http_client,
            streamable_http_client(f"http://127.0.0.1:{zos_port}/mcp", http_client=http_client) as (r, w),
            ClientSession(r, w, message_handler=_on_msg) as session,
        ):
            await session.initialize()
            initial_tools = {t.name for t in (await session.list_tools()).tools}
            assert "echo_ping" not in initial_tools

            # 1. CLI `zos module attach` -> appears live in tools/list + broadcasts list_changed
            res = await asyncio.to_thread(
                runner.invoke,
                cli_app,
                ["module", "attach", "echo", "--url", f"http://127.0.0.1:{echo_port}/mcp"],
            )
            assert res.exit_code == 0, res.output

            await _wait_until(
                lambda: runtime.upstream_manager.get_provider("echo") is not None
                and runtime.upstream_manager.get_provider("echo").is_online()
            )
            await _wait_until(lambda: len(list_changed_events) >= 1)
            tools_after_attach = {t.name for t in (await session.list_tools()).tools}
            assert "echo_ping" in tools_after_attach

            # 2. CLI `zos module disable` -> disappears live
            prev_changes = len(list_changed_events)
            res_dis = await asyncio.to_thread(runner.invoke, cli_app, ["module", "disable", "echo"])
            assert res_dis.exit_code == 0, res_dis.output

            await _wait_until(lambda: runtime.upstream_manager.get_provider("echo") is None)
            await _wait_until(lambda: len(list_changed_events) > prev_changes)
            assert "echo_ping" not in {t.name for t in (await session.list_tools()).tools}

            # 3. CLI `zos module enable` -> reappears live
            prev_changes = len(list_changed_events)
            res_en = await asyncio.to_thread(runner.invoke, cli_app, ["module", "enable", "echo"])
            assert res_en.exit_code == 0, res_en.output

            await _wait_until(
                lambda: runtime.upstream_manager.get_provider("echo") is not None
                and runtime.upstream_manager.get_provider("echo").is_online()
            )
            await _wait_until(lambda: len(list_changed_events) > prev_changes)
            assert "echo_ping" in {t.name for t in (await session.list_tools()).tools}

            # 4. CLI `zos module uninstall` -> disappears live
            res_un = await asyncio.to_thread(runner.invoke, cli_app, ["module", "uninstall", "echo"])
            assert res_un.exit_code == 0, res_un.output
            await _wait_until(lambda: runtime.upstream_manager.get_provider("echo") is None)

            # 5. CLI `zos upstream add` + `set-token` + `remove` -> bearer upstream loads live
            res_up = await asyncio.to_thread(
                runner.invoke,
                cli_app,
                [
                    "upstream",
                    "add",
                    "vaulted",
                    "--url",
                    f"http://127.0.0.1:{auth_port}/mcp",
                    "--auth",
                    "bearer",
                    "--default-tier",
                    "read",
                ],
            )
            assert res_up.exit_code == 0, res_up.output
            await _wait_until(lambda: runtime.upstream_manager.get_provider("vaulted") is not None)

            res_tok = await asyncio.to_thread(
                runner.invoke,
                cli_app,
                ["upstream", "set-token", "vaulted"],
                input=f"{secret_pat}\n",
            )
            assert res_tok.exit_code == 0, res_tok.output
            await _wait_until(
                lambda: runtime.upstream_manager.get_provider("vaulted") is not None
                and runtime.upstream_manager.get_provider("vaulted").is_online()
            )
            assert "vaulted_secret_op" in {t.name for t in (await session.list_tools()).tools}

            res_rm = await asyncio.to_thread(runner.invoke, cli_app, ["upstream", "remove", "vaulted"])
            assert res_rm.exit_code == 0, res_rm.output
            await _wait_until(lambda: runtime.upstream_manager.get_provider("vaulted") is None)

            # 6. CLI `zos device add` / `disable` / `enable` / `remove` -> synced in ActuatorManager
            res_da = await asyncio.to_thread(runner.invoke, cli_app, ["device", "add", "studio"])
            assert res_da.exit_code == 0, res_da.output
            await _wait_until(lambda: runtime.actuator_manager.get_provider("studio") is not None)

            res_dd = await asyncio.to_thread(runner.invoke, cli_app, ["device", "disable", "studio"])
            assert res_dd.exit_code == 0, res_dd.output
            await _wait_until(lambda: runtime.actuator_manager.get_provider("studio") is None)

            res_de = await asyncio.to_thread(runner.invoke, cli_app, ["device", "enable", "studio"])
            assert res_de.exit_code == 0, res_de.output
            await _wait_until(lambda: runtime.actuator_manager.get_provider("studio") is not None)

            res_dr = await asyncio.to_thread(runner.invoke, cli_app, ["device", "remove", "studio"])
            assert res_dr.exit_code == 0, res_dr.output
            await _wait_until(lambda: runtime.actuator_manager.get_provider("studio") is None)


async def test_burst_notifications_coalesce_and_reconcile_is_idempotent(db_pool: Any) -> None:
    """Installing 5 providers in a burst coalesces into <= 2 reconciles and broadcasts list_changed."""
    db_url = get_test_database_url()
    init = await init_principal_and_space(db_pool, principal_slug="owner")
    principal_id = init["principal"]["id"]
    space_id = init["space"]["id"]

    port = free_port()
    cfg = Settings(database_url=db_url, zos_secret_key=generate_secret_key())
    zos_app = create_app(cfg, upstream_connect_timeout_s=3.0)

    broadcasts = 0

    async with (
        run_asgi_server(_build_fake_mcp_app("hello"), port=port),
        zos_app.router.lifespan_context(zos_app),
    ):
        runtime = zos_app.state.zos
        runtime.sync_listener.coalesce_window_s = 0.15

        orig_broadcast = runtime.sessions.broadcast_tools_changed

        async def _counting_broadcast() -> None:
            nonlocal broadcasts
            broadcasts += 1
            await orig_broadcast()

        runtime.sessions.broadcast_tools_changed = _counting_broadcast

        slugs = [f"burst{i}" for i in range(1, 6)]
        for slug in slugs:
            await create_remote_upstream(
                db_pool,
                principal_id=principal_id,
                space_id=space_id,
                slug=slug,
                url=f"http://127.0.0.1:{port}/mcp",
                auth_mode="none",
                default_tier="read",
            )

        # Fire 5 rapid notifications back-to-back (plus a duplicate!)
        for slug in slugs:
            await notify_change(db_pool, kind="provider", slug=slug, action="install")
        await notify_change(db_pool, kind="provider", slug="burst1", action="install")

        await _wait_until(
            lambda: all(
                runtime.upstream_manager.get_provider(s) is not None
                and runtime.upstream_manager.get_provider(s).is_online()
                for s in slugs
            )
        )

        assert runtime.sync_listener.reconcile_count <= 2
        assert broadcasts == 1

        # Idempotency check: re-notifying an already-synced online provider does not broadcast again
        prev_reconciles = runtime.sync_listener.reconcile_count
        await notify_change(db_pool, kind="provider", slug="burst1", action="install")
        await _wait_until(lambda: runtime.sync_listener.reconcile_count > prev_reconciles)
        assert broadcasts == 1


async def test_listener_reconnects_and_reconciles_full_db_after_drop(db_pool: Any) -> None:
    """A dropped LISTEN connection reconnects automatically and runs a full DB reconcile."""
    db_url = get_test_database_url()
    init = await init_principal_and_space(db_pool, principal_slug="owner")
    principal_id = init["principal"]["id"]
    space_id = init["space"]["id"]

    port = free_port()
    cfg = Settings(database_url=db_url, zos_secret_key=generate_secret_key())
    zos_app = create_app(cfg, upstream_connect_timeout_s=3.0)

    async with (
        run_asgi_server(_build_fake_mcp_app("ping"), port=port),
        zos_app.router.lifespan_context(zos_app),
    ):
        runtime = zos_app.state.zos
        listener = runtime.sync_listener
        listener.reconnect_base_s = 0.05
        listener.reconnect_max_s = 0.2

        pid = listener.listen_backend_pid
        assert pid is not None

        # Insert a new provider directly in Postgres WITHOUT sending NOTIFY, then kill LISTEN conn
        await create_remote_upstream(
            db_pool,
            principal_id=principal_id,
            space_id=space_id,
            slug="missed",
            url=f"http://127.0.0.1:{port}/mcp",
            auth_mode="none",
            default_tier="read",
        )
        async with db_pool.connection() as conn:
            await conn.execute("SELECT pg_terminate_backend(%s)", (pid,))
            await conn.commit()

        await _wait_until(lambda: listener.reconnect_count >= 1)
        await _wait_until(
            lambda: runtime.upstream_manager.get_provider("missed") is not None
            and runtime.upstream_manager.get_provider("missed").is_online()
        )
