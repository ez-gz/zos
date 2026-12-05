"""First-party channels: a cursor-based event feed plus subscriptions (ZCH1).

`channel_events` is an agent-readable feed, distinct from the `events` audit log.
Cursors are event ids. Appends take a transaction-scoped advisory lock so id order
equals commit order, which means a reader that has seen id N never later observes a
newly committed event with id < N (no cursor gaps under concurrent appends).

Delivery:
- **poll** (source of truth): `poll(ctx, cursor, ...)` with optional long-poll wait.
- **session**: best-effort `notifications/resources/updated` (uri `zos://channels/events`)
  to the subscribing client's live MCP connections. A hint to poll, never the payload.
- **webhook**: HMAC-SHA256 signed POST through an injectable sender, at most once.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from urllib.parse import urlparse
from uuid import UUID

import httpx
from psycopg import AsyncConnection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from zos.audit import canonical_json
from zos.auth.context import CallContext

logger = logging.getLogger(__name__)

CHANNELS_APPEND_LOCK_KEY = 0x5A4F535F4348414E  # "ZOS_CHAN"
EVENTS_RESOURCE_URI = "zos://channels/events"
MAX_PAYLOAD_BYTES = 8192
MAX_POLL_LIMIT = 200
DEFAULT_POLL_LIMIT = 50
MAX_WAIT_SECONDS = 25.0
MAX_SUBSCRIPTIONS_PER_CLIENT = 50
RESERVED_TOPIC_PREFIXES = ("approval.", "zos.", "core.")
TOPIC_APPROVAL_DECIDED = "approval.decided"

_TOPIC_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*)*$")
_MAX_TOPIC_LEN = 64

WebhookSender = Callable[[str, bytes, dict[str, str]], Awaitable[int]]


class ChannelError(ValueError):
    """Invalid channel request (bad topic, cursor, payload, URL, or unknown subscription)."""


class PushConnection(Protocol):
    async def send_resource_updated(self, uri: str) -> None: ...


def validate_topic(topic: str) -> str:
    cleaned = (topic or "").strip()
    if not cleaned or len(cleaned) > _MAX_TOPIC_LEN or not _TOPIC_RE.fullmatch(cleaned):
        raise ChannelError(
            f"Invalid topic {topic!r}: use dot-separated lowercase segments [a-z0-9_-], max {_MAX_TOPIC_LEN} chars"
        )
    return cleaned


def validate_topic_pattern(pattern: str) -> str:
    """A pattern is `*`, an exact topic, or a prefix ending in `.*` (e.g. `approval.*`)."""
    cleaned = (pattern or "").strip()
    if cleaned == "*":
        return cleaned
    if cleaned.endswith(".*"):
        validate_topic(cleaned[:-2])
        return cleaned
    return validate_topic(cleaned)


def topic_matches(pattern: str, topic: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith(".*"):
        return topic.startswith(pattern[:-1])
    return topic == pattern


def parse_cursor(cursor: Any) -> int:
    if cursor is None or cursor == "":
        return 0
    try:
        value = int(str(cursor).strip())
    except ValueError as exc:
        raise ChannelError(f"Invalid cursor {cursor!r}: expected a cursor string from a previous poll") from exc
    if value < 0:
        raise ChannelError("Invalid cursor: must be >= 0")
    return value


def _patterns_sql(patterns: list[str] | None) -> tuple[str, list[Any]]:
    """Translate validated topic patterns into a SQL predicate on `ce.topic`."""
    if not patterns or "*" in patterns:
        return "", []
    clauses: list[str] = []
    params: list[Any] = []
    for p in patterns:
        if p.endswith(".*"):
            clauses.append("ce.topic LIKE %s")
            params.append(p[:-1].replace("_", r"\_") + "%")
        else:
            clauses.append("ce.topic = %s")
            params.append(p)
    return " AND (" + " OR ".join(clauses) + ")", params


async def default_webhook_sender(url: str, body: bytes, headers: dict[str, str]) -> int:
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
        resp = await client.post(url, content=body, headers=headers)
        return resp.status_code


def validate_webhook_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ChannelError("Webhook url must be an absolute https:// URL")
    if parsed.username or parsed.password:
        raise ChannelError("Webhook url must not embed credentials")
    if len(cleaned) > 2048:
        raise ChannelError("Webhook url is too long")
    return cleaned


class ChannelService:
    """Durable event feed, subscription CRUD, long-poll wakeups, and push delivery."""

    def __init__(
        self,
        pool: AsyncConnectionPool[AsyncConnection[DictRow]],
        *,
        secret_key: str,
        webhook_sender: WebhookSender | None = None,
    ) -> None:
        self.pool = pool
        self._signing_root = hashlib.sha256(b"zos-channels-webhook:" + secret_key.encode("utf-8")).digest()
        self._webhook_sender = webhook_sender or default_webhook_sender
        self._signal = asyncio.Event()
        self._connections: dict[UUID, set[PushConnection]] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    # ---- live MCP sessions -------------------------------------------------

    def register_connection(self, client_id: UUID, conn: PushConnection) -> None:
        self._connections.setdefault(client_id, set()).add(conn)

    def unregister_connection(self, client_id: UUID, conn: PushConnection) -> None:
        conns = self._connections.get(client_id)
        if conns is None:
            return
        conns.discard(conn)
        if not conns:
            self._connections.pop(client_id, None)

    # ---- append --------------------------------------------------------------

    async def append(
        self,
        *,
        principal_id: UUID,
        space_id: UUID,
        topic: str,
        payload: dict[str, Any] | None = None,
        audience_client_id: UUID | None = None,
        source_client_id: UUID | None = None,
    ) -> dict[str, Any]:
        clean_topic = validate_topic(topic)
        body = payload or {}
        if not isinstance(body, dict):
            raise ChannelError("payload must be a JSON object")
        if len(canonical_json(body).encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ChannelError(f"payload exceeds {MAX_PAYLOAD_BYTES} bytes")
        async with self.pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (CHANNELS_APPEND_LOCK_KEY,))
            cur = await conn.execute(
                """
                INSERT INTO channel_events (
                    principal_id, space_id, topic, audience_client_id, source_client_id, payload
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, topic, audience_client_id, source_client_id, payload, created_at
                """,
                (principal_id, space_id, clean_topic, audience_client_id, source_client_id, Jsonb(body)),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        event = dict(row)
        event["principal_id"] = principal_id
        self._wake()
        self._spawn(self._dispatch(event))
        return self._render(event)

    def _wake(self) -> None:
        old, self._signal = self._signal, asyncio.Event()
        old.set()

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for in-flight push deliveries (tests and shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ---- read ----------------------------------------------------------------

    async def head(self, principal_id: UUID) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS head FROM channel_events WHERE principal_id = %s",
                (principal_id,),
            )
            row = await cur.fetchone()
        return int(row["head"]) if row is not None else 0

    async def poll(
        self,
        ctx: CallContext,
        *,
        cursor: Any = None,
        topics: list[str] | None = None,
        limit: int = DEFAULT_POLL_LIMIT,
        wait_s: float = 0.0,
    ) -> dict[str, Any]:
        after = parse_cursor(cursor)
        patterns = [validate_topic_pattern(t) for t in topics] if topics else None
        clamped = max(1, min(int(limit), MAX_POLL_LIMIT))
        wait = max(0.0, min(float(wait_s), MAX_WAIT_SECONDS))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            signal = self._signal
            result = await self._poll_once(ctx, after=after, patterns=patterns, limit=clamped)
            remaining = deadline - loop.time()
            if result["events"] or remaining <= 0:
                return result
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(signal.wait(), timeout=remaining)

    async def _poll_once(
        self,
        ctx: CallContext,
        *,
        after: int,
        patterns: list[str] | None,
        limit: int,
    ) -> dict[str, Any]:
        topic_sql, topic_params = _patterns_sql(patterns)
        include_broadcast = ctx.trust_ceiling == "owner"
        async with self.pool.connection() as conn:
            # Head first: any event committed later gets a larger id (append lock), so
            # advancing the cursor to `head` on an empty page can never skip an event.
            cur = await conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS head FROM channel_events WHERE principal_id = %s",
                (ctx.principal_id,),
            )
            head_row = await cur.fetchone()
            head = int(head_row["head"]) if head_row is not None else 0
            cur = await conn.execute(
                f"""
                SELECT ce.id, ce.topic, ce.audience_client_id, ce.source_client_id, ce.payload,
                       ce.created_at, c.name AS source_client_name
                FROM channel_events ce
                LEFT JOIN clients c ON c.id = ce.source_client_id
                WHERE ce.principal_id = %s
                  AND ce.id > %s
                  AND ce.id <= %s
                  AND (ce.audience_client_id = %s OR (ce.audience_client_id IS NULL AND %s))
                  {topic_sql}
                ORDER BY ce.id ASC
                LIMIT %s
                """,
                (ctx.principal_id, after, head, ctx.client_id, include_broadcast, *topic_params, limit + 1),
            )
            rows = [dict(r) for r in await cur.fetchall()]
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = int(rows[-1]["id"]) if has_more else max(after, head)
        return {
            "events": [self._render(r) for r in rows],
            "next_cursor": str(next_cursor),
            "has_more": has_more,
        }

    @staticmethod
    def _render(row: dict[str, Any]) -> dict[str, Any]:
        source: dict[str, Any]
        if row.get("source_client_id") is None:
            source = {"kind": "core"}
        else:
            source = {"kind": "client", "client": row.get("source_client_name") or str(row["source_client_id"])}
        created = row.get("created_at")
        return {
            "id": str(row["id"]),
            "cursor": str(row["id"]),
            "topic": row["topic"],
            "direct": row.get("audience_client_id") is not None,
            "source": source,
            "payload": row.get("payload") or {},
            "created_at": created.isoformat() if created is not None else None,
        }

    # ---- subscriptions --------------------------------------------------------

    def webhook_secret(self, subscription_id: UUID | str) -> str:
        return hmac.new(self._signing_root, str(subscription_id).encode("utf-8"), hashlib.sha256).hexdigest()

    def sign(self, subscription_id: UUID | str, body: bytes) -> str:
        key = self.webhook_secret(subscription_id).encode("utf-8")
        return "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest()

    async def subscribe(
        self,
        ctx: CallContext,
        *,
        topic: str,
        target: str = "session",
        url: str | None = None,
    ) -> dict[str, Any]:
        pattern = validate_topic_pattern(topic)
        if target not in ("session", "webhook"):
            raise ChannelError("target must be 'session' or 'webhook'")
        clean_url = validate_webhook_url(url or "") if target == "webhook" else None
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM channel_subscriptions
                WHERE principal_id = %s AND client_id = %s AND deleted_at IS NULL
                """,
                (ctx.principal_id, ctx.client_id),
            )
            cnt_row = await cur.fetchone()
            if cnt_row is not None and int(cnt_row["cnt"]) >= MAX_SUBSCRIPTIONS_PER_CLIENT:
                raise ChannelError(f"Subscription limit reached ({MAX_SUBSCRIPTIONS_PER_CLIENT} per client)")
            cur = await conn.execute(
                """
                INSERT INTO channel_subscriptions (principal_id, space_id, client_id, topic, target, url)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, topic, target, url, created_at
                """,
                (ctx.principal_id, ctx.space_id, ctx.client_id, pattern, target, clean_url),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        out = self._render_sub(dict(row))
        if target == "webhook":
            out["secret"] = self.webhook_secret(row["id"])
        return out

    async def list_subscriptions(self, ctx: CallContext) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT id, topic, target, url, created_at, last_delivery_at, last_error
                FROM channel_subscriptions
                WHERE principal_id = %s AND client_id = %s AND deleted_at IS NULL
                ORDER BY created_at ASC
                """,
                (ctx.principal_id, ctx.client_id),
            )
            return [self._render_sub(dict(r)) for r in await cur.fetchall()]

    async def unsubscribe(self, ctx: CallContext, subscription_id: str) -> bool:
        try:
            sub_uuid = UUID(str(subscription_id))
        except ValueError as exc:
            raise ChannelError("Invalid subscription id") from exc
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE channel_subscriptions SET deleted_at = now()
                WHERE id = %s AND principal_id = %s AND client_id = %s AND deleted_at IS NULL
                RETURNING id
                """,
                (sub_uuid, ctx.principal_id, ctx.client_id),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    @staticmethod
    def _render_sub(row: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": str(row["id"]),
            "topic": row["topic"],
            "target": row["target"],
        }
        if row.get("url"):
            out["url"] = row["url"]
        for key in ("created_at", "last_delivery_at"):
            if row.get(key) is not None:
                out[key] = row[key].isoformat()
        if row.get("last_error"):
            out["last_error"] = row["last_error"]
        return out

    # ---- push delivery ----------------------------------------------------------

    async def _dispatch(self, event: dict[str, Any]) -> None:
        try:
            subs = await self._matching_subscriptions(event)
        except Exception:
            logger.warning("Channel dispatch lookup failed for event %s", event.get("id"), exc_info=True)
            return
        rendered = self._render(event)
        notified: set[UUID] = set()
        for sub in subs:
            if sub["target"] == "session":
                client_id = sub["client_id"]
                if client_id in notified:
                    continue
                notified.add(client_id)
                for conn in list(self._connections.get(client_id, ())):
                    try:
                        await conn.send_resource_updated(EVENTS_RESOURCE_URI)
                    except Exception:
                        logger.debug("Channel session push failed", exc_info=True)
            elif sub["target"] == "webhook":
                await self._deliver_webhook(sub, rendered)

    async def _matching_subscriptions(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT s.id, s.client_id, s.topic, s.target, s.url
                FROM channel_subscriptions s
                JOIN clients c ON c.id = s.client_id
                WHERE s.principal_id = %s
                  AND s.deleted_at IS NULL
                  AND c.disabled_at IS NULL
                  AND (
                        s.client_id = %s
                     OR (%s::uuid IS NULL AND c.trust_ceiling = 'owner')
                  )
                ORDER BY s.created_at ASC
                """,
                (event["principal_id"], event.get("audience_client_id"), event.get("audience_client_id")),
            )
            rows = [dict(r) for r in await cur.fetchall()]
        return [r for r in rows if topic_matches(r["topic"], event["topic"])]

    async def _deliver_webhook(self, sub: dict[str, Any], rendered: dict[str, Any]) -> None:
        body = canonical_json({"subscription_id": str(sub["id"]), "event": rendered}).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-ZOS-Event-Id": rendered["id"],
            "X-ZOS-Subscription-Id": str(sub["id"]),
            "X-ZOS-Signature": self.sign(sub["id"], body),
        }
        error: str | None = None
        try:
            status = await self._webhook_sender(sub["url"], body, headers)
            if not 200 <= int(status) < 300:
                error = f"HTTP {status}"
        except Exception as exc:
            error = type(exc).__name__
        try:
            async with self.pool.connection() as conn:
                await conn.execute(
                    """
                    UPDATE channel_subscriptions
                    SET last_delivery_at = CASE WHEN %s::text IS NULL THEN now() ELSE last_delivery_at END,
                        last_error = %s
                    WHERE id = %s
                    """,
                    (error, error, sub["id"]),
                )
                await conn.commit()
        except Exception:
            logger.debug("Failed to record webhook delivery state", exc_info=True)
