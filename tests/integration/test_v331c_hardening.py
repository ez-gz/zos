"""Integration tests for V331C: no double execution, upstream keepalive/reconnect, and approval sweeper."""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import httpx2
import mcp_types as types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from tests.conftest import get_test_database_url
from tests.e2e.helpers import free_port, run_asgi_server
from zos.admin_service import AdminService
from zos.app import create_app
from zos.audit import args_digest
from zos.auth.context import CallContext
from zos.config import Settings
from zos.db.queries import init_principal_and_space
from zos.policy.approvals import ISSUER_PENDING_APPROVAL
from zos.providers.base import DownstreamMCPContext, current_downstream_mcp
from zos.providers.mcp_upstream import McpUpstreamProvider, _is_pre_send_error
from zos.router import SessionTracker
from zos.vault import CredentialVault, generate_secret_key


async def _wait_until(predicate: Any, *, timeout_s: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        val = predicate()
        if asyncio.iscoroutine(val):
            val = await val
        if val:
            return
        await asyncio.sleep(0.03)
    raise AssertionError(f"Condition not satisfied within {timeout_s}s")


def _build_faulty_upstream_app(
    *,
    executed: dict[str, int],
    drop_after_exec: dict[str, int],
    outage_state: dict[str, bool],
) -> Starlette:
    """Fake Streamable HTTP MCP server that can execute a tool and then drop the HTTP response."""
    async def on_list_tools(rctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="send_msg",
                    description="Non-idempotent write tool",
                    input_schema={"type": "object", "properties": {"body": {"type": "string"}}},
                ),
                types.Tool(
                    name="fetch_item",
                    description="Idempotent read tool",
                    input_schema={"type": "object", "properties": {}},
                ),
            ]
        )

    async def on_call_tool(rctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        executed[params.name] = executed.get(params.name, 0) + 1
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"ok:{params.name}:{executed[params.name]}")],
        )

    mcp_server: Server[Any] = Server(
        "flaky-upstream",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )

    sm = StreamableHTTPSessionManager(
        app=mcp_server,
        json_response=True,
        stateless=True,
        security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    inner_asgi: ASGIApp = StreamableHTTPASGIApp(sm)

    class _FaultWrapper:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return

            if outage_state.get("down", False):
                # Force a connection drop / 503 during simulated outage
                raise RuntimeError("simulated upstream outage")

            # Buffer request body so we can inspect method/tool name while still forwarding verbatim
            chunks: list[bytes] = []
            while True:
                msg = await receive()
                if msg["type"] == "http.request":
                    chunks.append(msg.get("body", b""))
                    if not msg.get("more_body", False):
                        break
                elif msg["type"] == "http.disconnect":
                    break
            body = b"".join(chunks)

            should_drop_after_exec = False
            with contextlib.suppress(Exception):
                payload = json.loads(body.decode("utf-8"))
                if payload.get("method") == "tools/call":
                    tool_name = str((payload.get("params") or {}).get("name") or "")
                    remaining = drop_after_exec.get(tool_name, 0)
                    if remaining > 0:
                        drop_after_exec[tool_name] = remaining - 1
                        should_drop_after_exec = True

            sent_once = False
            done_ev = asyncio.Event()

            async def _replay_receive() -> dict[str, Any]:
                nonlocal sent_once
                if not sent_once:
                    sent_once = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await done_ev.wait()
                return {"type": "http.disconnect"}

            if not should_drop_after_exec:
                try:
                    await self.app(scope, _replay_receive, send)
                finally:
                    done_ev.set()
                return

            # Execute the tool handler completely, then abort the HTTP response before headers/body
            # reach the caller — simulating a mid-call drop AFTER execution on the upstream.
            async def _discard_send(_message: Any) -> None:
                return None

            try:
                await self.app(scope, _replay_receive, _discard_send)
            finally:
                done_ev.set()
            raise RuntimeError("simulated drop right after execution")

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        async with sm.run():
            yield

    app = Starlette(
        routes=[Route("/healthz", lambda _req: PlainTextResponse("ok"))],
        lifespan=lifespan,
    )
    app.mount("/mcp", _FaultWrapper(inner_asgi))
    return app


async def test_no_double_execution_on_mid_call_drop_and_retry_for_read_or_pre_send(
    db_pool: Any,
) -> None:
    """Mid-call drop on write/external tool never retries; read tool and pre-send errors retry once."""
    db_url = get_test_database_url()
    secret_key = generate_secret_key()
    await init_principal_and_space(db_pool, principal_slug="owner")
    svc = AdminService(db_pool)
    client_res = await svc.register_bearer_client(name="retry-test-client")
    bearer_token = client_res["token"]

    # Explicitly configure tiers & allow policy so both tools execute without approval gates
    await svc.set_tool_tier(pattern="flaky_send_msg", tier="write")
    await svc.set_tool_tier(pattern="flaky_fetch_item", tier="read")
    await svc.set_policy(pattern="flaky_*", decision="allow", client_identifier="retry-test-client")

    executed: dict[str, int] = {}
    drop_after_exec: dict[str, int] = {"send_msg": 1, "fetch_item": 1}
    outage_state: dict[str, bool] = {"down": False}

    up_port = free_port()
    zos_port = free_port()

    sessions = SessionTracker()
    upstream_provider = McpUpstreamProvider(
        namespace="flaky",
        url=f"http://127.0.0.1:{up_port}/mcp",
        token_source=None,
        sessions=sessions,
        connect_timeout_s=5.0,
        ping_interval_s=30.0,
        reconnect_base_s=0.05,
        reconnect_max_s=0.1,
    )
    cfg = Settings(
        database_url=db_url,
        zos_base_url=f"http://127.0.0.1:{zos_port}",
        zos_secret_key=secret_key,
    )
    zos_app = create_app(cfg, extra_providers=[upstream_provider], upstream_connect_timeout_s=5.0)
    # Attach app's real SessionTracker so broadcasts flow cleanly
    upstream_provider.sessions = zos_app.state.zos.sessions

    async with (
        run_asgi_server(
            _build_faulty_upstream_app(
                executed=executed,
                drop_after_exec=drop_after_exec,
                outage_state=outage_state,
            ),
            port=up_port,
        ),
        run_asgi_server(zos_app, port=zos_port),
    ):
        assert await upstream_provider.ensure_connected(broadcast_on_change=False)

        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {bearer_token}"}) as http_client,
            streamable_http_client(f"http://127.0.0.1:{zos_port}/mcp", http_client=http_client) as (r, w),
            ClientSession(r, w) as session,
        ):
            await session.initialize()

            # 1. Write tool executes then drops mid-call -> MUST NOT retry (exec count == 1)
            res_write = await session.call_tool("flaky_send_msg", {"body": "wire $100"})
            assert res_write.is_error is True
            err_text = res_write.content[0].text
            assert "UPSTREAM_DISCONNECTED_MID_CALL" in err_text
            assert "outcome unknown" in err_text.lower()
            assert executed.get("send_msg") == 1

            # Wait for background reconnect (or reconnect on next call)
            await _wait_until(lambda: upstream_provider.is_online())

            # 2. Read tool drops once after exec -> safe to retry once and succeeds!
            res_read = await session.call_tool("flaky_fetch_item", {})
            assert res_read.is_error is False
            assert "ok:fetch_item:2" in res_read.content[0].text
            assert executed.get("fetch_item") == 2

        # 3. Pre-send failure (ConnectError before request reaches upstream) on a write tool -> retries once!
        class _PreSendFailSession:
            async def call_tool(self, *_args: Any, **_kwargs: Any) -> Any:
                raise httpx2.ConnectError("connection refused before send")

        init_info = await AdminService(db_pool).get_owner()
        ctx = CallContext(
            principal_id=init_info["id"],
            principal_slug=init_info["slug"],
            space_id=client_res["client"]["default_space_id"]
            if "default_space_id" in client_res["client"]
            else init_info["id"],
            space_slug="main",
            client_id=client_res["client"]["id"],
            client_name="retry-test-client",
            client_kind="bearer",
            token_id=client_res["token_id"],
            trust_ceiling="owner",
            scopes=("mcp",),
        )
        # Swap live session with one that raises pre-send ConnectError on attempt 0
        upstream_provider._session = _PreSendFailSession()  # type: ignore[assignment]
        upstream_provider._last_connect_ok = True
        tok = current_downstream_mcp.set(
            DownstreamMCPContext(
                server_session=None,
                request_id="req-presend",
                call_ctx=ctx,
                exposed_tool="flaky_send_msg",
                tier="write",
            )
        )
        try:
            res_presend = await upstream_provider.call_tool("send_msg", {"body": "after-presend"}, ctx)
        finally:
            current_downstream_mcp.reset(tok)

        assert res_presend.is_error is False
        assert "ok:send_msg:2" in res_presend.content[0].text
        assert executed.get("send_msg") == 2


async def test_closed_resource_error_after_execution_runs_once_and_dead_stream_reconnects_first(
    db_pool: Any,
) -> None:
    """Receive-side ClosedResourceError after write execution must NOT retry; dead stream reconnects before send."""
    assert _is_pre_send_error(anyio.ClosedResourceError()) is False
    assert _is_pre_send_error(anyio.BrokenResourceError()) is False
    assert _is_pre_send_error(httpx2.ConnectError("refused")) is True
    assert _is_pre_send_error(httpx2.ConnectTimeout("timeout")) is True
    assert _is_pre_send_error(ConnectionRefusedError("refused")) is True

    init = await init_principal_and_space(db_pool, principal_slug="owner")
    client_res = await AdminService(db_pool).register_bearer_client(name="closed-res-client")
    ctx = CallContext(
        principal_id=init["principal"]["id"],
        principal_slug="owner",
        space_id=init["space"]["id"],
        space_slug="main",
        client_id=client_res["client"]["id"],
        client_name="closed-res-client",
        client_kind="bearer",
        token_id=client_res["token_id"],
        trust_ceiling="owner",
        scopes=("mcp",),
    )

    executed: dict[str, int] = {}
    drop_after_exec: dict[str, int] = {}
    outage_state: dict[str, bool] = {"down": False}
    up_port = free_port()

    provider = McpUpstreamProvider(
        namespace="closedres",
        url=f"http://127.0.0.1:{up_port}/mcp",
        token_source=None,
        sessions=SessionTracker(),
        connect_timeout_s=5.0,
        ping_interval_s=30.0,
        reconnect_base_s=0.05,
        reconnect_max_s=0.1,
    )

    async with run_asgi_server(
        _build_faulty_upstream_app(
            executed=executed,
            drop_after_exec=drop_after_exec,
            outage_state=outage_state,
        ),
        port=up_port,
    ):
        try:
            assert await provider.ensure_connected(broadcast_on_change=False)
            real_session = provider._session
            assert real_session is not None

            # 1. Execute write tool on the real upstream, then simulate receive-side ClosedResourceError
            class _ExecThenClosedReceiveSession:
                async def call_tool(self, raw_name: str, args: dict[str, Any], meta: Any = None) -> Any:
                    await real_session.call_tool(raw_name, args, meta=meta)
                    raise anyio.ClosedResourceError()

            provider._session = _ExecThenClosedReceiveSession()  # type: ignore[assignment]
            tok = current_downstream_mcp.set(
                DownstreamMCPContext(
                    server_session=None,
                    request_id="req-closed-recv",
                    call_ctx=ctx,
                    exposed_tool="closedres_send_msg",
                    tier="write",
                )
            )
            try:
                res = await provider.call_tool("send_msg", {"body": "once-only"}, ctx)
            finally:
                current_downstream_mcp.reset(tok)

            assert res.is_error is True
            assert "UPSTREAM_DISCONNECTED_MID_CALL" in res.content[0].text
            assert executed.get("send_msg") == 1

            # Wait for background reconnect to restore a fresh live session
            await _wait_until(lambda: provider.is_online())

            # 2. If the local stream is ALREADY closed BEFORE calling a write tool,
            # `_session_is_alive()` detects it pre-send, reconnects FIRST, and executes once cleanly!
            assert provider._write_stream is not None
            provider._write_stream.close()
            assert provider._session_is_alive() is False

            tok2 = current_downstream_mcp.set(
                DownstreamMCPContext(
                    server_session=None,
                    request_id="req-dead-before-send",
                    call_ctx=ctx,
                    exposed_tool="closedres_send_msg",
                    tier="write",
                )
            )
            try:
                res2 = await provider.call_tool("send_msg", {"body": "after-dead-stream"}, ctx)
            finally:
                current_downstream_mcp.reset(tok2)

            assert res2.is_error is False
            assert "ok:send_msg:2" in res2.content[0].text
            assert executed.get("send_msg") == 2
        finally:
            await provider.aclose()


async def test_upstream_keepalive_marks_offline_and_reconnects_in_background() -> None:
    """Keepalive ping detects silent upstream drop, marks offline, and reconnects in background."""
    executed: dict[str, int] = {}
    drop_after_exec: dict[str, int] = {}
    outage_state: dict[str, bool] = {"down": False}

    up_port = free_port()
    sessions = SessionTracker()
    broadcasts = 0

    orig_broadcast = sessions.broadcast_tools_changed

    async def _count_broadcast() -> None:
        nonlocal broadcasts
        broadcasts += 1
        await orig_broadcast()

    sessions.broadcast_tools_changed = _count_broadcast  # type: ignore[method-assign]

    provider = McpUpstreamProvider(
        namespace="keepalive",
        url=f"http://127.0.0.1:{up_port}/mcp",
        token_source=None,
        sessions=sessions,
        connect_timeout_s=2.0,
        ping_interval_s=0.05,
        ping_timeout_s=0.15,
        reconnect_base_s=0.05,
        reconnect_max_s=0.1,
    )

    async with run_asgi_server(
        _build_faulty_upstream_app(
            executed=executed,
            drop_after_exec=drop_after_exec,
            outage_state=outage_state,
        ),
        port=up_port,
    ):
        try:
            assert await provider.ensure_connected(broadcast_on_change=False)
            assert provider.is_online() is True
            broadcasts = 0

            # Simulate upstream outage with ZERO tool calls -> keepalive ping detects it!
            outage_state["down"] = True
            await _wait_until(lambda: not provider.is_online(), timeout_s=3.0)
            assert broadcasts >= 1

            # Restore upstream -> background reconnect brings it back online automatically!
            prev_broadcasts = broadcasts
            outage_state["down"] = False
            await _wait_until(lambda: provider.is_online(), timeout_s=3.0)
            assert broadcasts > prev_broadcasts
        finally:
            await provider.aclose()


async def test_lifespan_periodic_approval_sweeper_purges_expired_args_without_traffic(
    db_pool: Any,
) -> None:
    """Periodic lifespan sweeper expires overdue rows and purges encrypted args with zero traffic."""
    db_url = get_test_database_url()
    secret_key = generate_secret_key()
    init = await init_principal_and_space(db_pool, principal_slug="owner")
    client_res = await AdminService(db_pool).register_bearer_client(name="sweep-client")

    vault = CredentialVault(secret_key)
    approval_id = "expired_sweep_test_row"
    args = {"to": "bob@example.com", "body": "sensitive payload"}
    blob = vault.encrypt(
        args,
        principal_id=init["principal"]["id"],
        issuer=ISSUER_PENDING_APPROVAL,
        account=approval_id,
    )
    past = datetime.now(UTC) - timedelta(seconds=5)
    async with db_pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO pending_approvals (
                id, principal_id, space_id, client_id, tool,
                args_digest, args_ciphertext, args_nonce, key_version,
                status, created_at, expires_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s)
            """,
            (
                approval_id,
                init["principal"]["id"],
                init["space"]["id"],
                client_res["client"]["id"],
                "gmail_send",
                args_digest(args),
                blob.ciphertext,
                blob.nonce,
                blob.key_version,
                past - timedelta(seconds=60),
                past,
            ),
        )
        await conn.commit()

    cfg = Settings(database_url=db_url, zos_secret_key=secret_key)
    zos_app = create_app(cfg, approval_sweep_interval_s=0.05)

    async with zos_app.router.lifespan_context(zos_app):
        async def _is_purged() -> bool:
            async with db_pool.connection() as conn:
                cur = await conn.execute(
                    "SELECT status, args_ciphertext, args_nonce FROM pending_approvals WHERE id = %s",
                    (approval_id,),
                )
                row = await cur.fetchone()
            return (
                row is not None
                and row["status"] == "expired"
                and row["args_ciphertext"] is None
                and row["args_nonce"] is None
            )

        await _wait_until(_is_purged, timeout_s=3.0)
