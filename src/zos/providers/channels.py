"""Core-owned `channels` ToolProvider (ZCH1).

Registered in the ProviderRegistry like any other provider, so every `channels_*`
call passes through the router's visibility -> allowance -> audit chain. Tiers are
core-pinned defaults (`ProviderTool.tier`); owner `tool_tiers` overrides still win.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import mcp_types as types

from zos.auth.context import CallContext
from zos.channels import (
    DEFAULT_POLL_LIMIT,
    MAX_POLL_LIMIT,
    MAX_WAIT_SECONDS,
    RESERVED_TOPIC_PREFIXES,
    ChannelError,
    ChannelService,
    validate_topic,
)
from zos.providers.base import ProviderKind, ProviderTool

CHANNELS_NAMESPACE = "channels"

_TOPIC_PATTERN_DESC = "Topic pattern: exact topic (e.g. 'approval.decided'), prefix ('approval.*'), or '*'."


def _tools() -> list[ProviderTool]:
    return [
        ProviderTool(
            name="poll",
            description=(
                "Read the ZOS event feed after `cursor`. Returns events addressed to you (e.g. "
                "'approval.decided' for your approval requests) plus broadcasts, and `next_cursor` "
                "to pass on the next call. Store the cursor to catch up after reconnecting. "
                "Set wait_s (<=25) to long-poll for new events."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "cursor": {"type": "string", "description": "next_cursor from a previous poll; omit for the start of the feed."},
                    "topics": {"type": "array", "items": {"type": "string"}, "description": _TOPIC_PATTERN_DESC},
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_POLL_LIMIT, "default": DEFAULT_POLL_LIMIT},
                    "wait_s": {"type": "number", "minimum": 0, "maximum": MAX_WAIT_SECONDS, "default": 0},
                },
                "additionalProperties": False,
            },
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            tier="read",
        ),
        ProviderTool(
            name="publish",
            description=(
                "Publish an event (JSON object payload, <=8 KiB) to a topic, broadcast to the owner's "
                f"other agents. Topics starting with {', '.join(RESERVED_TOPIC_PREFIXES)} are reserved for ZOS."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "payload": {"type": "object"},
                },
                "required": ["topic"],
                "additionalProperties": False,
            },
            destructive_hint=False,
            idempotent_hint=False,
            tier="write",
        ),
        ProviderTool(
            name="subscribe",
            description=(
                "Subscribe this client's live MCP sessions to a topic pattern. Matching events trigger a "
                "notifications/resources/updated hint (uri zos://channels/events); call channels_poll to read them."
            ),
            input_schema={
                "type": "object",
                "properties": {"topic": {"type": "string", "description": _TOPIC_PATTERN_DESC}},
                "required": ["topic"],
                "additionalProperties": False,
            },
            destructive_hint=False,
            idempotent_hint=False,
            tier="write",
        ),
        ProviderTool(
            name="webhook_add",
            description=(
                "Deliver matching events to an https webhook (signed: X-ZOS-Signature = sha256 HMAC of the body "
                "with the returned secret, shown once). At-most-once; use channels_poll to reconcile."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": _TOPIC_PATTERN_DESC},
                    "url": {"type": "string", "description": "https:// endpoint"},
                },
                "required": ["topic", "url"],
                "additionalProperties": False,
            },
            destructive_hint=False,
            idempotent_hint=False,
            tier="external",
        ),
        ProviderTool(
            name="subscriptions_list",
            description="List this client's active channel subscriptions.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            tier="read",
        ),
        ProviderTool(
            name="unsubscribe",
            description="Remove one of this client's channel subscriptions by id.",
            input_schema={
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
                "additionalProperties": False,
            },
            destructive_hint=False,
            idempotent_hint=True,
            tier="write",
        ),
    ]


def _ok(data: Any) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(data, indent=2, sort_keys=True))],
    )


def _err(msg: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=msg)], is_error=True)


class ChannelsProvider:
    """Router-visible provider for the first-party event feed and subscriptions."""

    def __init__(self, service: ChannelService) -> None:
        self.service = service
        self._tools = _tools()

    @property
    def namespace(self) -> str:
        return CHANNELS_NAMESPACE

    @property
    def kind(self) -> ProviderKind:
        return "core"

    @property
    def provider_id(self) -> UUID | None:
        return None

    def is_online(self) -> bool:
        return True

    async def list_tools(self) -> list[ProviderTool]:
        return list(self._tools)

    async def call_tool(self, name: str, args: dict[str, Any], ctx: CallContext) -> types.CallToolResult:
        try:
            if name == "poll":
                topics = args.get("topics")
                if topics is not None and not (isinstance(topics, list) and all(isinstance(t, str) for t in topics)):
                    raise ChannelError("topics must be a list of strings")
                return _ok(
                    await self.service.poll(
                        ctx,
                        cursor=args.get("cursor"),
                        topics=topics,
                        limit=int(args.get("limit", DEFAULT_POLL_LIMIT)),
                        wait_s=float(args.get("wait_s", 0) or 0),
                    )
                )
            if name == "publish":
                topic = validate_topic(str(args.get("topic", "")))
                if topic.startswith(RESERVED_TOPIC_PREFIXES):
                    raise ChannelError(f"Topic {topic!r} is reserved for ZOS")
                payload = args.get("payload") or {}
                event = await self.service.append(
                    principal_id=ctx.principal_id,
                    space_id=ctx.space_id,
                    topic=topic,
                    payload=payload,
                    source_client_id=ctx.client_id,
                )
                return _ok({"id": event["id"], "cursor": event["cursor"], "topic": event["topic"]})
            if name == "subscribe":
                return _ok(await self.service.subscribe(ctx, topic=str(args.get("topic", "")), target="session"))
            if name == "webhook_add":
                return _ok(
                    await self.service.subscribe(
                        ctx, topic=str(args.get("topic", "")), target="webhook", url=str(args.get("url", ""))
                    )
                )
            if name == "subscriptions_list":
                return _ok({"subscriptions": await self.service.list_subscriptions(ctx)})
            if name == "unsubscribe":
                removed = await self.service.unsubscribe(ctx, str(args.get("id", "")))
                if not removed:
                    return _err("Subscription not found.")
                return _ok({"removed": True})
        except (ChannelError, TypeError, ValueError) as exc:
            return _err(str(exc))
        return _err(f"Unknown channels tool: {name}")
