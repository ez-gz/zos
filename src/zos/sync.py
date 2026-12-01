"""Live cross-process provider/device/owner synchronization via Postgres LISTEN/NOTIFY.

CLI mutations (`zos module ...`, `zos device ...`, `zos catalog ...`, `zos upstream ...`,
`zos owner rename ...`) write to Postgres and emit a lightweight `NOTIFY zos_providers`
event containing strictly `{"kind", "slug", "action"}` (never tokens, secrets, or config).

The running ZOS server holds a dedicated autocommit LISTEN connection, coalesces bursts of
notifications into serialized, idempotent reconciles against Postgres, broadcasts a single
`notifications/tools/list_changed` per changed batch, and performs a full reconcile after
any connection drop/reconnect.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import re
from typing import Any, Literal

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from zos.config import Settings
from zos.db.queries import get_owner_display_name, get_remote_upstream, list_remote_upstreams
from zos.instructions import load_mcp_instructions
from zos.providers.actuator import ActuatorManager
from zos.providers.upstream_manager import UpstreamManager
from zos.router.sessions import SessionTracker

logger = logging.getLogger(__name__)

CHANNEL_PROVIDERS = "zos_providers"

NotifyKind = Literal["provider", "device", "owner"]
ALLOWED_NOTIFY_KINDS: frozenset[str] = frozenset({"provider", "device", "owner"})
_ACTION_RE = re.compile(r"^[a-z0-9_.-]{1,40}$")


def build_notify_payload(*, kind: NotifyKind, slug: str = "", action: str) -> str:
    """Serialize a strict `{kind, slug, action}` payload (never tokens or config values)."""
    if kind not in ALLOWED_NOTIFY_KINDS:
        raise ValueError(f"Invalid notify kind {kind!r}; expected one of {sorted(ALLOWED_NOTIFY_KINDS)}")
    clean_action = action.strip().lower()
    if not _ACTION_RE.match(clean_action):
        raise ValueError(f"Invalid notify action {action!r}")
    clean_slug = slug.strip().lower()
    if len(clean_slug) > 64:
        raise ValueError(f"Notify slug too long: {len(clean_slug)} chars")
    return json.dumps(
        {"kind": kind, "slug": clean_slug, "action": clean_action},
        separators=(",", ":"),
        sort_keys=True,
    )


async def notify_change(
    pool: AsyncConnectionPool[AsyncConnection[DictRow]],
    *,
    kind: NotifyKind,
    slug: str = "",
    action: str,
) -> str:
    """Emit a `NOTIFY zos_providers` event after a committed DB mutation. Returns the JSON payload."""
    payload = build_notify_payload(kind=kind, slug=slug, action=action)
    async with pool.connection() as conn:
        await conn.execute("SELECT pg_notify(%s, %s)", (CHANNEL_PROVIDERS, payload))
        await conn.commit()
    return payload


class ProviderSyncListener:
    """Maintains a dedicated Postgres LISTEN connection and reconciles live runtime state."""

    def __init__(
        self,
        *,
        database_url: str,
        pool: AsyncConnectionPool[AsyncConnection[DictRow]],
        settings: Settings,
        upstream_manager: UpstreamManager,
        actuator_manager: ActuatorManager,
        mcp_server: Any,
        sessions: SessionTracker,
        coalesce_window_s: float = 0.05,
        module_connect_attempts: int = 8,
        module_connect_delay_s: float = 0.25,
        reconnect_base_s: float = 0.5,
        reconnect_max_s: float = 30.0,
        keepalive_interval_s: float = 30.0,
    ) -> None:
        self.database_url = database_url
        self.pool = pool
        self.settings = settings
        self.upstream_manager = upstream_manager
        self.actuator_manager = actuator_manager
        self.mcp_server = mcp_server
        self.sessions = sessions

        self.coalesce_window_s = max(0.0, coalesce_window_s)
        self.module_connect_attempts = max(1, module_connect_attempts)
        self.module_connect_delay_s = max(0.01, module_connect_delay_s)
        self.reconnect_base_s = max(0.05, reconnect_base_s)
        self.reconnect_max_s = max(self.reconnect_base_s, reconnect_max_s)
        self.keepalive_interval_s = max(0.5, keepalive_interval_s)

        self._stop_event = asyncio.Event()
        self._ready_event = asyncio.Event()
        self._flush_event = asyncio.Event()
        self._reconcile_lock = asyncio.Lock()

        self._pending_providers: dict[str, set[str]] = {}
        self._pending_devices: dict[str, set[str]] = {}
        self._pending_owner = False
        self._pending_full = False

        self._listen_task: asyncio.Task[None] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._conn: psycopg.AsyncConnection[dict[str, Any]] | None = None

        # Observable counters for diagnostics and tests.
        self.reconcile_count = 0
        self.reconnect_count = 0
        self.batch_condition = asyncio.Condition()

    @property
    def listen_backend_pid(self) -> int | None:
        """Postgres backend PID of the active LISTEN connection, or None when disconnected."""
        conn = self._conn
        if conn is None or conn.closed:
            return None
        return int(conn.info.backend_pid)

    async def start(self, *, ready_timeout_s: float = 10.0) -> None:
        """Start background LISTEN and coalesced reconcile tasks; wait until initial LISTEN is active."""
        if self._listen_task is not None:
            return
        self._stop_event.clear()
        self._ready_event.clear()
        self._worker_task = asyncio.create_task(
            self._reconcile_worker(),
            name="zos-provider-sync-reconciler",
        )
        self._listen_task = asyncio.create_task(
            self._listen_loop(),
            name="zos-provider-sync-listener",
        )
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=ready_timeout_s)
        except TimeoutError:
            logger.warning(
                "Timed out waiting %.1fs for initial LISTEN %s; continuing in background",
                ready_timeout_s,
                CHANNEL_PROVIDERS,
            )

    async def stop(self) -> None:
        """Stop background tasks and close the LISTEN connection cleanly."""
        self._stop_event.set()
        self._flush_event.set()

        for task in (self._listen_task, self._worker_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._listen_task, self._worker_task):
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(task, timeout=5.0)
        self._listen_task = None
        self._worker_task = None

        conn = self._conn
        self._conn = None
        if conn is not None and not conn.closed:
            with contextlib.suppress(Exception):
                await conn.close()

    def _enqueue_payload(self, raw_payload: str) -> None:
        try:
            data = json.loads(raw_payload)
        except json.JSONDecodeError:
            logger.warning("Ignoring non-JSON NOTIFY on %s", CHANNEL_PROVIDERS)
            return
        if not isinstance(data, dict):
            logger.warning("Ignoring malformed NOTIFY payload on %s", CHANNEL_PROVIDERS)
            return
        kind = str(data.get("kind") or "").strip().lower()
        slug = str(data.get("slug") or "").strip().lower()
        action = str(data.get("action") or "").strip().lower()
        if kind not in ALLOWED_NOTIFY_KINDS:
            logger.warning("Ignoring unknown NOTIFY kind %r on %s", kind, CHANNEL_PROVIDERS)
            return

        if kind == "owner":
            self._pending_owner = True
        elif kind == "provider":
            if slug:
                self._pending_providers.setdefault(slug, set()).add(action)
            else:
                self._pending_full = True
        elif kind == "device":
            if slug:
                self._pending_devices.setdefault(slug, set()).add(action)
            else:
                self._pending_full = True
        self._flush_event.set()

    async def _listen_loop(self) -> None:
        backoff = self.reconnect_base_s
        has_connected_once = False

        while not self._stop_event.is_set():
            conn: psycopg.AsyncConnection[dict[str, Any]] | None = None
            try:
                conn = await psycopg.AsyncConnection.connect(
                    self.database_url,
                    autocommit=True,
                    row_factory=dict_row,
                )
                self._conn = conn
                await conn.execute(f"LISTEN {CHANNEL_PROVIDERS}")
                backoff = self.reconnect_base_s

                if has_connected_once:
                    self.reconnect_count += 1
                    logger.info(
                        "Reconnected LISTEN %s (reconnect #%d); scheduling full reconcile",
                        CHANNEL_PROVIDERS,
                        self.reconnect_count,
                    )
                    self._pending_full = True
                    self._flush_event.set()
                else:
                    has_connected_once = True
                    self._ready_event.set()

                while not self._stop_event.is_set():
                    received_any = False
                    async for notify in conn.notifies(timeout=self.keepalive_interval_s):
                        received_any = True
                        if self._stop_event.is_set():
                            break
                        self._enqueue_payload(notify.payload)
                    if self._stop_event.is_set():
                        break
                    if not received_any:
                        # Lightweight keepalive probe to surface half-open TCP drops promptly.
                        await conn.execute("SELECT 1")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                logger.warning(
                    "LISTEN %s connection dropped (%s); reconnecting in %.2fs",
                    CHANNEL_PROVIDERS,
                    exc,
                    backoff,
                )
            finally:
                if self._conn is conn:
                    self._conn = None
                if conn is not None and not conn.closed:
                    with contextlib.suppress(Exception):
                        await conn.close()

            if self._stop_event.is_set():
                break
            jitter = random.uniform(0.0, backoff * 0.25)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff + jitter)
            backoff = min(self.reconnect_max_s, backoff * 2.0)

    async def _reconcile_worker(self) -> None:
        while not self._stop_event.is_set():
            await self._flush_event.wait()
            if self._stop_event.is_set():
                break
            if self.coalesce_window_s > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.coalesce_window_s)
                if self._stop_event.is_set():
                    break

            self._flush_event.clear()
            do_full = self._pending_full
            providers = self._pending_providers
            devices = self._pending_devices
            do_owner = self._pending_owner
            self._pending_full = False
            self._pending_providers = {}
            self._pending_devices = {}
            self._pending_owner = False

            if not (do_full or providers or devices or do_owner):
                continue

            try:
                async with self._reconcile_lock:
                    self.reconcile_count += 1
                    tools_changed = False
                    if do_full:
                        tools_changed = await self._reconcile_all_locked()
                    else:
                        for slug, actions in providers.items():
                            if await self._reconcile_provider_locked(slug, actions):
                                tools_changed = True
                        for slug, actions in devices.items():
                            if await self._reconcile_device_locked(slug, actions):
                                tools_changed = True
                        if do_owner:
                            await self._reconcile_owner_locked()

                    if tools_changed:
                        await self.sessions.broadcast_tools_changed()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Provider sync reconcile batch failed: %s", exc)
            finally:
                async with self.batch_condition:
                    self.batch_condition.notify_all()

    async def _connect_provider(self, slug: str, *, is_module: bool) -> bool:
        provider = self.upstream_manager.get_provider(slug)
        if provider is None:
            return False
        attempts = self.module_connect_attempts if is_module else 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            if self._stop_event.is_set():
                return False
            if provider.is_online():
                return True
            try:
                if await provider.ensure_connected(broadcast_on_change=False):
                    return True
            except Exception as exc:
                last_exc = exc
            if attempt + 1 < attempts:
                await asyncio.sleep(self.module_connect_delay_s)
        if last_exc is not None or not provider.is_online():
            logger.warning(
                "Synced upstream '%s' could not connect after %d attempt(s): %s",
                slug,
                attempts,
                last_exc or provider.last_error or "unreachable",
            )
        return provider.is_online()

    async def _reconcile_provider_locked(self, slug: str, actions: set[str]) -> bool:
        row = await get_remote_upstream(self.pool, slug=slug)
        existing = self.upstream_manager.get_managed(slug)

        if row is None or not row.get("enabled", True):
            if existing is None:
                return False
            await self.upstream_manager.hot_remove(slug, broadcast=False)
            return True

        cfg = row["config"] if isinstance(row.get("config"), dict) else {}
        url = str(cfg.get("url") or "").strip()
        auth_mode = str(cfg.get("auth_mode") or "none").lower()
        default_tier = str(cfg.get("default_tier") or "external").lower()
        cred_id = row.get("credential_id")
        is_module = bool(cfg.get("is_module", False))

        if existing is not None:
            if "set_token" in actions and cred_id is not None:
                await self.upstream_manager.hot_update_bearer_token(slug, cred_id, broadcast=False)
                return True

            config_matches = (
                existing.provider_id == row["id"]
                and existing.url == url
                and existing.auth_mode == auth_mode
                and existing.credential_id == cred_id
                and existing.default_tier == default_tier
            )
            if config_matches and "upgrade" not in actions:
                auth_ready = auth_mode == "none" or (
                    existing.token_source is not None and existing.token_source.has_credential()
                )
                if existing.provider.is_online() or not auth_ready:
                    return False
                return await self._connect_provider(slug, is_module=is_module)

        entry = await self.upstream_manager.hot_register_from_row(row, connect=False, broadcast=False)
        auth_ready = entry.auth_mode == "none" or (
            entry.token_source is not None and entry.token_source.has_credential()
        )
        if auth_ready:
            await self._connect_provider(slug, is_module=is_module)
        return True

    async def _reconcile_device_locked(self, slug: str, actions: set[str]) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT id, slug, enabled
                FROM providers
                WHERE kind = 'actuator' AND slug = %s
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (slug,),
            )
            row = await cur.fetchone()

        existing = self.actuator_manager.get_provider(slug)
        if row is None:
            if existing is None:
                return False
            return await self.actuator_manager.remove_device(slug, broadcast=False)

        if not row["enabled"]:
            if existing is None:
                return False
            return await self.actuator_manager.disable_device(slug, broadcast=False)

        changed = False
        if "rotate" in actions and existing is not None:
            was_online = await self.actuator_manager.disconnect_device(
                slug,
                reason="Device token rotated",
                broadcast=False,
            )
            changed = changed or was_online

        if existing is None:
            self.actuator_manager.enable_device(slug, provider_id=row["id"])
        return changed

    async def _reconcile_owner_locked(self) -> None:
        if self.settings.instructions_file.strip():
            return
        self.mcp_server.instructions = load_mcp_instructions(
            owner_display_name=await get_owner_display_name(self.pool)
        )

    async def _reconcile_all_locked(self) -> bool:
        tools_changed = False

        # 1. Reconcile remote MCP upstreams & container modules
        rows = await list_remote_upstreams(self.pool)
        enabled_by_slug = {str(r["slug"]): r for r in rows if r.get("enabled", True)}
        for slug in list(self.upstream_manager.managed_slugs()):
            if slug not in enabled_by_slug:
                await self.upstream_manager.hot_remove(slug, broadcast=False)
                tools_changed = True
        for slug in enabled_by_slug:
            if await self._reconcile_provider_locked(slug, set()):
                tools_changed = True

        # 2. Reconcile dial-in devices
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, slug FROM providers WHERE kind = 'actuator' AND enabled = true"
            )
            device_rows = await cur.fetchall()
        enabled_devices = {str(r["slug"]): r["id"] for r in device_rows}
        for slug in list(self.actuator_manager.registered_slugs()):
            if slug not in enabled_devices and await self.actuator_manager.remove_device(slug, broadcast=False):
                tools_changed = True
        for slug, pid in enabled_devices.items():
            if self.actuator_manager.get_provider(slug) is None:
                self.actuator_manager.enable_device(slug, provider_id=pid)

        # 3. Refresh owner display name in MCP instructions
        await self._reconcile_owner_locked()
        return tools_changed

    async def reconcile_now(self) -> bool:
        """Run an immediate serialized full reconcile (useful for tests/diagnostics)."""
        async with self._reconcile_lock:
            self.reconcile_count += 1
            changed = await self._reconcile_all_locked()
            if changed:
                await self.sessions.broadcast_tools_changed()
            return changed
