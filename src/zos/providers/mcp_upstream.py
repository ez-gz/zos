"""Generic upstream Streamable-HTTP MCP proxy provider (`McpUpstreamProvider`).

Connects to any remote Streamable HTTP MCP server using a generic `UpstreamTokenSource`
(e.g. vault-backed OAuth credential), caches upstream tools dynamically, forwards
`tools/call` verbatim (including structuredContent & isError), refreshes on upstream
`notifications/tools/list_changed`, retries once on HTTP 401 after token refresh, and
forwards upstream form elicitation to downstream clients with audit logging.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any, cast
from uuid import UUID

import httpx2
import mcp_types as types
from mcp.client.session import ClientRequestContext, ClientSession, IncomingMessage
from mcp.client.streamable_http import streamable_http_client
from zos_module_sdk.caller import MCP_CALLER_META_KEY, sign_mcp_caller

from zos.auth.context import CallContext
from zos.policy.elicitation import session_supports_elicitation
from zos.providers.base import (
    DownstreamMCPContext,
    ProviderKind,
    ProviderTool,
    UpstreamTokenSource,
    current_downstream_mcp,
)
from zos.router.naming import format_tool_name, sanitize_upstream_tool_name
from zos.router.sessions import SessionTracker
from zos.vault import CredentialRevokedError

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT_S = 15.0
DEFAULT_HTTP_READ_TIMEOUT_S = 120.0
UPSTREAM_PING_INTERVAL_SECONDS = 20.0
UPSTREAM_PING_TIMEOUT_SECONDS = 10.0
UPSTREAM_RECONNECT_BASE_SECONDS = 1.0
UPSTREAM_RECONNECT_MAX_SECONDS = 30.0


def _stream_is_closed(stream: Any) -> bool:
    """Return True if an anyio stream (or MCP ContextSend/ReceiveStream wrapper) is closed."""
    cur = stream
    while cur is not None:
        if getattr(cur, "_closed", False):
            return True
        state = getattr(cur, "_state", None)
        if state is not None and (
            getattr(state, "open_send_channels", 1) == 0
            or getattr(state, "open_receive_channels", 1) == 0
        ):
            return True
        cur = getattr(cur, "_inner", None)
    return False


def _is_pre_send_error(exc: BaseException) -> bool:
    """Return True only when `exc` clearly occurred before the HTTP request was sent upstream.

    Only connection-establishment errors qualify (`httpx2.ConnectError`, `httpx2.ConnectTimeout`,
    `ConnectionRefusedError`). Stream close/broken errors (`ClosedResourceError`,
    `BrokenResourceError`) are intentionally excluded because the MCP client can surface them
    when the response stream closes after the request has already been sent and executed.
    When in doubt, do not retry.
    """
    stack: list[BaseException] = [exc]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(
            cur,
            (
                httpx2.ConnectError,
                httpx2.ConnectTimeout,
                ConnectionRefusedError,
            ),
        ):
            return True
        if isinstance(cur, BaseExceptionGroup):
            stack.extend(cur.exceptions)
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        if cur.__context__ is not None:
            stack.append(cur.__context__)
    return False

ElicitationAuditFn = Callable[
    [CallContext, UUID | None, str, str, str, dict[str, Any]],
    Awaitable[None],
]
HttpClientFactory = Callable[[httpx2.Auth | None], httpx2.AsyncClient]


class UpstreamAuthFailedError(Exception):
    """Raised when upstream still returns 401 after refreshing the credential once."""


class ToolNameCollisionError(ValueError):
    """Raised when two upstream tools sanitize or truncate to the same exposed ZOS tool name."""


class _UpstreamBearerAuth(httpx2.Auth):
    """httpx2 Auth that injects a bearer token and refreshes once on HTTP 401."""

    def __init__(self, token_source: UpstreamTokenSource) -> None:
        self.token_source = token_source
        self.auth_failed_error: str | None = None

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        self.auth_failed_error = None
        try:
            token = await self.token_source.get_access_token(force_refresh=False)
        except CredentialRevokedError as exc:
            self.auth_failed_error = str(exc)
            raise UpstreamAuthFailedError(
                f"Upstream credential revoked or unavailable. {self.token_source.reconnect_hint}"
            ) from exc

        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request

        if response.status_code == 401:
            # Consume error response body before re-sending the request
            await response.aread()
            try:
                refreshed = await self.token_source.get_access_token(force_refresh=True)
            except CredentialRevokedError as exc:
                self.auth_failed_error = str(exc)
                raise UpstreamAuthFailedError(
                    f"Upstream authentication failed (401). {self.token_source.reconnect_hint}"
                ) from exc

            request.headers["Authorization"] = f"Bearer {refreshed}"
            response2 = yield request
            if response2.status_code == 401:
                self.auth_failed_error = (
                    f"Upstream authentication failed (401) after token refresh. "
                    f"{self.token_source.reconnect_hint}"
                )


def _convert_upstream_tools(
    mcp_tools: list[types.Tool],
    *,
    namespace: str | None = None,
) -> tuple[list[ProviderTool], dict[str, str]]:
    """Convert upstream MCP Tool definitions to ProviderTool + sanitized->raw name mapping.

    Sanitizes upstream tool names to `[a-zA-Z0-9_-]+` and rejects any exposed-name collision.
    Note: Upstream annotations are hints, not policy facts. Tier & readOnlyHint/openWorldHint
    always come from ZOS `tool_tiers` + `client_policies`. Omitting `destructive_hint` preserves
    `None` so `build_tool_annotations` applies the MCP spec default (`True` for write/external,
    `False` for read) unless upstream explicitly asserts `False`.
    """
    converted: list[ProviderTool] = []
    local_to_raw: dict[str, str] = {}
    seen_exposed: dict[str, str] = {}
    for tool in mcp_tools:
        sanitized = sanitize_upstream_tool_name(tool.name)
        exposed = format_tool_name(namespace, sanitized) if namespace else sanitized
        if exposed in seen_exposed:
            raise ToolNameCollisionError(
                f"Tool name collision in provider '{namespace or ''}': "
                f"{seen_exposed[exposed]!r} and {tool.name!r} both map to {exposed!r}"
            )
        seen_exposed[exposed] = tool.name
        local_to_raw[sanitized] = tool.name

        read_only: bool | None = None
        destructive: bool | None = None
        idempotent: bool | None = None
        if tool.annotations is not None:
            if tool.annotations.read_only_hint is not None:
                read_only = bool(tool.annotations.read_only_hint)
            if tool.annotations.destructive_hint is not None:
                destructive = bool(tool.annotations.destructive_hint)
            idempotent = tool.annotations.idempotent_hint
        converted.append(
            ProviderTool(
                name=sanitized,
                description=tool.description or "",
                input_schema=dict(tool.input_schema or {"type": "object", "properties": {}}),
                read_only_hint=read_only,
                destructive_hint=destructive,
                idempotent_hint=idempotent,
            )
        )
    return converted, local_to_raw


class McpUpstreamProvider:
    """Generic Streamable HTTP MCP upstream ToolProvider (kind='upstream')."""

    def __init__(
        self,
        *,
        namespace: str,
        url: str,
        token_source: UpstreamTokenSource | None,
        sessions: SessionTracker,
        provider_id_getter: Callable[[], UUID | None] | None = None,
        audit_elicitation: ElicitationAuditFn | None = None,
        http_client_factory: HttpClientFactory | None = None,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        transport: str = "mcp",
        auth_mode: str = "oauth",
        on_auth_failed: Callable[[str], Awaitable[None]] | None = None,
        on_tools_updated: Callable[[list[ProviderTool]], Awaitable[None]] | None = None,
        caller_secret_getter: Callable[[], Awaitable[str | None]] | None = None,
        ping_interval_s: float = UPSTREAM_PING_INTERVAL_SECONDS,
        ping_timeout_s: float = UPSTREAM_PING_TIMEOUT_SECONDS,
        reconnect_base_s: float = UPSTREAM_RECONNECT_BASE_SECONDS,
        reconnect_max_s: float = UPSTREAM_RECONNECT_MAX_SECONDS,
    ) -> None:
        self._namespace = namespace
        self.url = url
        self.transport = transport
        self.backend = "mcp"
        self.auth_mode = auth_mode
        self.token_source = token_source
        self.sessions = sessions
        self._provider_id_getter = provider_id_getter
        self._audit_elicitation = audit_elicitation
        self._http_client_factory = http_client_factory
        self._connect_timeout_s = connect_timeout_s
        self._on_auth_failed = on_auth_failed
        self._on_tools_updated = on_tools_updated
        self._caller_secret_getter = caller_secret_getter
        self._ping_interval_s = max(0.01, float(ping_interval_s))
        self._ping_timeout_s = max(0.01, float(ping_timeout_s))
        self._reconnect_base_s = max(0.01, float(reconnect_base_s))
        self._reconnect_max_s = max(self._reconnect_base_s, float(reconnect_max_s))

        self._session: ClientSession | None = None
        self._read_stream: Any = None
        self._write_stream: Any = None
        self._auth: _UpstreamBearerAuth | None = None
        self._tools: list[ProviderTool] = []
        self._local_to_raw: dict[str, str] = {}
        self._last_connect_ok = False
        self._last_error: str | None = None
        self._needs_reconnect = False
        self._closed = False

        self._session_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._ready_event: asyncio.Event | None = None
        self._connect_lock = asyncio.Lock()
        self._call_lock = asyncio.Lock()
        self._current_downstream: DownstreamMCPContext | None = None
        self._refresh_tasks: set[asyncio.Task[None]] = set()

    @property
    def namespace(self) -> str:
        return self._namespace

    @property
    def kind(self) -> ProviderKind:
        return "upstream"

    @property
    def provider_id(self) -> UUID | None:
        return self._provider_id_getter() if self._provider_id_getter is not None else None

    @property
    def tool_count(self) -> int:
        return len(self._tools)

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def needs_reconnect(self) -> bool:
        ts_flag = bool(getattr(self.token_source, "needs_reconnect", False))
        return self._needs_reconnect or ts_flag

    @property
    def status(self) -> str:
        if self.is_online():
            return "online"
        if self.needs_reconnect:
            return "needs_reconnect"
        if self.token_source is not None and not self.token_source.has_credential():
            return "not_configured"
        return "offline"

    def clear_needs_reconnect(self) -> None:
        self._needs_reconnect = False
        self._last_error = None
        if self.token_source is not None and hasattr(self.token_source, "clear_needs_reconnect"):
            self.token_source.clear_needs_reconnect()

    def _has_auth_ready(self) -> bool:
        return self.token_source is None or self.token_source.has_credential()

    def _reconnect_hint(self) -> str:
        if self.token_source is not None:
            return self.token_source.reconnect_hint
        return f"Check upstream '{self._namespace}' connectivity."

    def is_online(self) -> bool:
        """Online iff auth is ready (or none) and the last connect/list succeeded."""
        return (
            self._has_auth_ready()
            and not self.needs_reconnect
            and self._last_connect_ok
            and self._session is not None
        )

    def _session_is_alive(self) -> bool:
        """True only when the session, its background task, and transport streams are open."""
        if not self.is_online():
            return False
        if self._session_task is not None and self._session_task.done():
            return False
        if _stream_is_closed(self._write_stream):
            return False
        return not _stream_is_closed(self._read_stream)

    def _build_http_client(self, auth: httpx2.Auth | None) -> httpx2.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory(auth)
        return httpx2.AsyncClient(
            auth=auth,
            timeout=httpx2.Timeout(30.0, read=DEFAULT_HTTP_READ_TIMEOUT_S),
        )

    async def ensure_connected(self, *, broadcast_on_change: bool = True) -> bool:
        """Lazily open (or verify) the long-lived upstream MCP ClientSession."""
        if not self._has_auth_ready():
            await self.disconnect(broadcast_on_change=broadcast_on_change)
            return False

        async with self._connect_lock:
            if (
                self._session_is_alive()
                and self._session_task is not None
                and not self._session_task.done()
            ):
                return True

            was_online = self._last_connect_ok
            await self._teardown_session_locked()

            stop_event = asyncio.Event()
            ready_event = asyncio.Event()
            self._stop_event = stop_event
            self._ready_event = ready_event
            self._last_error = None

            task = asyncio.create_task(
                self._run_session_loop(stop_event, ready_event),
                name=f"zos-mcp-upstream-{self._namespace}",
            )
            self._session_task = task

            try:
                await asyncio.wait_for(ready_event.wait(), timeout=self._connect_timeout_s)
            except TimeoutError:
                self._last_error = f"Timed out connecting to upstream MCP '{self._namespace}'"
                self._last_connect_ok = False
                await self._teardown_session_locked()

            now_online = self.is_online()
            if broadcast_on_change and now_online != was_online:
                await self.sessions.broadcast_tools_changed()
            return now_online

    async def disconnect(
        self,
        *,
        broadcast_on_change: bool = True,
        schedule_reconnect: bool = False,
    ) -> None:
        """Tear down any live upstream session and mark offline."""
        if not schedule_reconnect:
            await self._cancel_background_reconnect()
        async with self._connect_lock:
            was_online = self._last_connect_ok
            await self._teardown_session_locked()
            self._tools = []
            self._local_to_raw = {}
            self._last_connect_ok = False
        if broadcast_on_change and was_online:
            await self.sessions.broadcast_tools_changed()
        if schedule_reconnect:
            self._schedule_background_reconnect()

    async def aclose(self) -> None:
        """Clean shutdown hook called from ASGI lifespan exit."""
        self._closed = True
        await self._cancel_background_reconnect()
        for t in list(self._refresh_tasks):
            t.cancel()
        self._refresh_tasks.clear()
        await self.disconnect(broadcast_on_change=False)

    def _schedule_background_reconnect(self) -> None:
        if self._closed or self.needs_reconnect or not self._has_auth_ready():
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(
            self._run_reconnect_loop(),
            name=f"zos-mcp-upstream-reconnect-{self._namespace}",
        )

    async def _cancel_background_reconnect(self) -> None:
        task = self._reconnect_task
        self._reconnect_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=2.0)

    async def _run_reconnect_loop(self) -> None:
        backoff = self._reconnect_base_s
        try:
            while not self._closed and not self.needs_reconnect and self._has_auth_ready():
                jitter = random.uniform(0.0, backoff * 0.25)
                await asyncio.sleep(backoff + jitter)
                if self._closed or self.needs_reconnect or not self._has_auth_ready() or self.is_online():
                    return
                try:
                    ok = await self.ensure_connected(broadcast_on_change=True)
                    if ok:
                        logger.info("Upstream MCP '%s' reconnected in background", self._namespace)
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "Background reconnect for upstream MCP '%s' failed: %s",
                        self._namespace,
                        exc,
                    )
                backoff = min(self._reconnect_max_s, backoff * 2.0)
        finally:
            if self._reconnect_task is asyncio.current_task():
                self._reconnect_task = None

    async def _teardown_session_locked(self) -> None:
        stop_ev = self._stop_event
        task = self._session_task
        self._stop_event = None
        self._ready_event = None
        self._session_task = None
        self._session = None
        self._read_stream = None
        self._write_stream = None
        self._auth = None
        if stop_ev is not None:
            stop_ev.set()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=5.0)

    async def _run_session_loop(
        self,
        stop_event: asyncio.Event,
        ready_event: asyncio.Event,
    ) -> None:
        auth = _UpstreamBearerAuth(self.token_source) if self.token_source is not None else None
        self._auth = auth
        http_client = self._build_http_client(auth)

        try:
            async with (
                http_client,
                streamable_http_client(self.url, http_client=http_client) as (read_s, write_s),
                ClientSession(
                    read_s,
                    write_s,
                    elicitation_callback=self._on_upstream_elicitation,
                    message_handler=self._on_upstream_message,
                ) as session,
            ):
                await session.initialize()
                tools_res = await session.list_tools()
                self._tools, self._local_to_raw = _convert_upstream_tools(
                    list(tools_res.tools),
                    namespace=self._namespace,
                )
                if self._on_tools_updated is not None:
                    try:
                        await self._on_tools_updated(list(self._tools))
                    except Exception as exc:
                        logger.warning(
                            "Failed applying manifest tiers for '%s': %s", self._namespace, exc
                        )
                self._session = session
                self._read_stream = read_s
                self._write_stream = write_s
                self._last_connect_ok = True
                self._needs_reconnect = False
                self._last_error = None
                logger.info(
                    "Upstream MCP '%s' connected (%s) with %d tool(s)",
                    self._namespace,
                    self.url,
                    len(self._tools),
                )
                ready_event.set()
                while not stop_event.is_set():
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=self._ping_interval_s)
                    if stop_event.is_set():
                        break
                    await asyncio.wait_for(session.send_ping(), timeout=self._ping_timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_msg = (
                (auth.auth_failed_error if auth is not None else None)
                or (
                    f"Keepalive ping timed out for upstream '{self._namespace}'"
                    if isinstance(exc, TimeoutError)
                    else str(exc)
                )
            )
            self._last_error = err_msg
            if (auth is not None and auth.auth_failed_error) or isinstance(
                exc, (UpstreamAuthFailedError, CredentialRevokedError)
            ):
                self._needs_reconnect = True
                if self._on_auth_failed is not None:
                    try:
                        await self._on_auth_failed(err_msg)
                    except Exception as cb_exc:
                        logger.warning(
                            "Failed recording needs_reconnect for upstream '%s': %s",
                            self._namespace,
                            cb_exc,
                        )
            logger.warning("Upstream MCP '%s' connection error: %s", self._namespace, err_msg)
        finally:
            was_ready = ready_event.is_set()
            was_online = self._last_connect_ok
            self._session = None
            self._read_stream = None
            self._write_stream = None
            self._last_connect_ok = False
            if not was_ready:
                ready_event.set()
            elif was_online and not stop_event.is_set():
                # Unexpected mid-session drop or keepalive failure -> mark offline, notify clients,
                # and reconnect in the background.
                try:
                    await self.sessions.broadcast_tools_changed()
                except Exception as b_exc:
                    logger.warning(
                        "Failed broadcasting tools/list_changed after drop of '%s': %s",
                        self._namespace,
                        b_exc,
                    )
                self._schedule_background_reconnect()

    async def _on_upstream_message(self, message: IncomingMessage) -> None:
        if isinstance(message, types.ToolListChangedNotification):
            logger.info("Upstream MCP '%s' emitted tools/list_changed; refreshing cache", self._namespace)
            task = asyncio.create_task(self._refresh_tools_and_broadcast())
            self._refresh_tasks.add(task)
            task.add_done_callback(self._refresh_tasks.discard)

    async def _refresh_tools_and_broadcast(self) -> None:
        session = self._session
        if session is None:
            return
        try:
            tools_res = await session.list_tools()
            self._tools, self._local_to_raw = _convert_upstream_tools(
                list(tools_res.tools),
                namespace=self._namespace,
            )
            if self._on_tools_updated is not None:
                try:
                    await self._on_tools_updated(list(self._tools))
                except Exception as tier_exc:
                    logger.warning(
                        "Failed applying manifest tiers for '%s' on tools refresh: %s",
                        self._namespace,
                        tier_exc,
                    )
            await self.sessions.broadcast_tools_changed()
        except Exception as exc:
            logger.warning("Failed refreshing tool list from upstream '%s': %s", self._namespace, exc)

    async def _on_upstream_elicitation(
        self,
        context: ClientRequestContext,
        params: types.ElicitRequestParams,
    ) -> types.ElicitResult | types.ErrorData:
        """Forward upstream form elicitation to downstream client if capable, else decline; audit."""
        downstream = self._current_downstream
        if downstream is None or not session_supports_elicitation(downstream.server_session):
            if downstream is not None and self._audit_elicitation is not None:
                await self._audit_elicitation(
                    downstream.call_ctx,
                    self.provider_id,
                    downstream.exposed_tool,
                    "decline",
                    "denied",
                    {"direction": "upstream", "reason": "client_no_elicitation"},
                )
            return types.ElicitResult(action="decline")

        assert downstream.server_session is not None
        try:
            if isinstance(params, types.ElicitRequestFormParams):
                result = await downstream.server_session.elicit_form(
                    message=params.message,
                    requested_schema=params.requested_schema,
                    related_request_id=downstream.request_id,
                )
            elif isinstance(params, types.ElicitRequestURLParams):
                result = await downstream.server_session.elicit_url(
                    message=params.message,
                    url=params.url,
                    elicitation_id=params.elicitation_id,
                    related_request_id=downstream.request_id,
                )
            else:
                result = types.ElicitResult(action="decline")
        except Exception as exc:
            logger.warning("Downstream elicitation forwarding failed for %s: %s", self._namespace, exc)
            result = types.ElicitResult(action="decline")

        if self._audit_elicitation is not None:
            outcome = "ok" if result.action == "accept" else "denied"
            await self._audit_elicitation(
                downstream.call_ctx,
                self.provider_id,
                downstream.exposed_tool,
                result.action,
                outcome,
                {"direction": "upstream", "action": result.action},
            )
        return result

    async def list_tools(self) -> list[ProviderTool]:
        if not self._has_auth_ready() or self.needs_reconnect:
            return []
        if not self.is_online():
            ok = await self.ensure_connected(broadcast_on_change=False)
            if not ok:
                return []
        return list(self._tools)

    async def call_tool(
        self,
        name: str,
        args: dict[str, Any],
        ctx: CallContext,
    ) -> types.CallToolResult:
        if self.needs_reconnect:
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=f"UPSTREAM_NEEDS_RECONNECT: '{self._namespace}' requires reconnection. {self._reconnect_hint()}",
                    )
                ],
                is_error=True,
            )
        if not self._has_auth_ready():
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=f"UPSTREAM_OFFLINE: '{self._namespace}' has no credential. {self._reconnect_hint()}",
                    )
                ],
                is_error=True,
            )

        downstream = current_downstream_mcp.get()

        # Serialize calls per upstream provider so upstream elicitation/create correlates 1:1
        # with the exact downstream client & request_id (zero cross-client misrouting).
        async with self._call_lock:
            self._current_downstream = downstream
            try:
                return await self._call_with_reconnect(name, args, ctx)
            finally:
                self._current_downstream = None

    async def _call_with_reconnect(
        self,
        name: str,
        args: dict[str, Any],
        ctx: CallContext,
    ) -> types.CallToolResult:
        for attempt in range(2):
            if not self._session_is_alive():
                connected = await self.ensure_connected(broadcast_on_change=True)
                if not connected:
                    err = self._last_error or f"upstream '{self._namespace}' is unreachable"
                    if self.needs_reconnect or "401" in err or "revoked" in err.lower() or "reconnect" in err.lower():
                        return types.CallToolResult(
                            content=[
                                types.TextContent(
                                    type="text",
                                    text=f"UPSTREAM_AUTH_FAILED: {err} {self._reconnect_hint()}",
                                )
                            ],
                            is_error=True,
                        )
                    return types.CallToolResult(
                        content=[
                            types.TextContent(
                                type="text",
                                text=f"UPSTREAM_OFFLINE: {err}",
                            )
                        ],
                        is_error=True,
                    )

            session = self._session
            auth = self._auth
            assert session is not None
            raw_name = self._local_to_raw.get(name, name)
            try:
                call_meta: dict[str, Any] | None = None
                if self._caller_secret_getter is not None:
                    caller_secret = await self._caller_secret_getter()
                    if caller_secret:
                        call_meta = {
                            MCP_CALLER_META_KEY: sign_mcp_caller(
                                caller_secret,
                                principal_id=str(ctx.principal_id),
                                client_id=str(ctx.client_id),
                                client_name=ctx.client_name,
                                tool=raw_name,
                                args=args,
                            )
                        }
                result = await session.call_tool(
                    raw_name,
                    args,
                    meta=cast(types.RequestParamsMeta, call_meta) if call_meta is not None else None,
                )
                if isinstance(result, types.CallToolResult):
                    return types.CallToolResult(
                        content=list(result.content),
                        structured_content=result.structured_content,
                        is_error=bool(result.is_error),
                    )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=str(result))],
                )
            except Exception as exc:
                # Check if failure was persistent 401 after refresh
                if (auth is not None and auth.auth_failed_error) or isinstance(
                    exc, (UpstreamAuthFailedError, CredentialRevokedError)
                ):
                    msg = (
                        (auth.auth_failed_error if auth and auth.auth_failed_error else str(exc))
                        or f"Upstream authentication failed (401). {self._reconnect_hint()}"
                    )
                    hint = self._reconnect_hint()
                    if hint not in msg:
                        msg = f"{msg} {hint}"
                    self._needs_reconnect = True
                    self._last_error = msg
                    if self._on_auth_failed is not None:
                        try:
                            await self._on_auth_failed(msg)
                        except Exception as cb_exc:
                            logger.warning(
                                "Failed recording needs_reconnect for upstream '%s': %s",
                                self._namespace,
                                cb_exc,
                            )
                    await self.disconnect(broadcast_on_change=True)
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=f"UPSTREAM_AUTH_FAILED: {msg}")],
                        is_error=True,
                    )

                logger.warning(
                    "Upstream MCP '%s' call '%s' failed (attempt %d): %s",
                    self._namespace,
                    name,
                    attempt + 1,
                    exc,
                )
                is_read_tier = (
                    self._current_downstream is not None
                    and self._current_downstream.tier == "read"
                )
                pre_send = _is_pre_send_error(exc)
                can_retry = attempt == 0 and (is_read_tier or pre_send)

                if can_retry:
                    # Safe to retry once: either tool is read-only or failure occurred before send.
                    await self.disconnect(broadcast_on_change=False, schedule_reconnect=False)
                    continue

                # Tear down dead session, broadcast offline status, and reconnect in background.
                await self.disconnect(broadcast_on_change=True, schedule_reconnect=True)
                if not is_read_tier and not pre_send:
                    return types.CallToolResult(
                        content=[
                            types.TextContent(
                                type="text",
                                text=(
                                    f"UPSTREAM_DISCONNECTED_MID_CALL: upstream '{self._namespace}' "
                                    f"disconnected mid-call while executing '{name}'; "
                                    f"outcome unknown, check before retrying ({exc})."
                                ),
                            )
                        ],
                        is_error=True,
                    )
                return types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text",
                            text=f"UPSTREAM_OFFLINE: upstream '{self._namespace}' call failed ({exc}).",
                        )
                    ],
                    is_error=True,
                )

        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"UPSTREAM_OFFLINE: '{self._namespace}' unavailable.")],
            is_error=True,
        )
