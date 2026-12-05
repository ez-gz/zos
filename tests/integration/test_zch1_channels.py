"""ZCH1: first-party channels (event feed, subscriptions, approval.decided)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from typing import Any
from uuid import UUID

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from tests.conftest import get_test_database_url
from tests.e2e.helpers import free_port, run_asgi_server
from tests.integration.test_m9c_async_approvals import FakeExternalShellProvider
from zos.app import create_app
from zos.auth.context import CallContext
from zos.channels import ChannelError, ChannelService
from zos.config import Settings
from zos.db.queries import create_bearer_client, init_principal_and_space
from zos.providers.channels import ChannelsProvider
from zos.router import ProviderRegistry, ToolRouter
from zos.vault import generate_secret_key

SECRET = generate_secret_key()


def _ctx(init: dict[str, Any], client: dict[str, Any], trust: str = "owner") -> CallContext:
    return CallContext(
        principal_id=init["principal"]["id"],
        principal_slug=init["principal"]["slug"],
        space_id=init["space"]["id"],
        space_slug=init["space"]["slug"],
        client_id=client["client"]["id"],
        client_name=client["client"]["name"],
        client_kind="bearer",
        trust_ceiling=trust,  # type: ignore[arg-type]
        token_id=UUID(int=0),
    )


async def _setup(db_pool) -> tuple[dict[str, Any], CallContext, CallContext, CallContext]:
    init = await init_principal_and_space(db_pool, principal_slug="owner")
    p_id, s_id = init["principal"]["id"], init["space"]["id"]
    a = await create_bearer_client(db_pool, principal_id=p_id, space_id=s_id, name="agent-a")
    b = await create_bearer_client(db_pool, principal_id=p_id, space_id=s_id, name="agent-b")
    u = await create_bearer_client(
        db_pool, principal_id=p_id, space_id=s_id, name="inbound-bot", trust_ceiling="untrusted"
    )
    return init, _ctx(init, a), _ctx(init, b), _ctx(init, u, "untrusted")


class FakeConn:
    def __init__(self) -> None:
        self.uris: list[str] = []

    async def send_resource_updated(self, uri: str) -> None:
        self.uris.append(uri)


async def test_append_poll_cursor_audience_and_long_poll(db_pool) -> None:
    init, a, b, u = await _setup(db_pool)
    svc = ChannelService(db_pool, secret_key=SECRET)
    p_id, s_id = init["principal"]["id"], init["space"]["id"]

    empty = await svc.poll(a)
    assert empty == {"events": [], "next_cursor": "0", "has_more": False}

    e1 = await svc.append(principal_id=p_id, space_id=s_id, topic="build.done", payload={"n": 1},
                          source_client_id=b.client_id)
    e2 = await svc.append(principal_id=p_id, space_id=s_id, topic="approval.decided", payload={"n": 2},
                          audience_client_id=a.client_id)
    e3 = await svc.append(principal_id=p_id, space_id=s_id, topic="build.failed", payload={"n": 3})

    # Owner client A: broadcasts + its own direct events, in cursor order.
    page = await svc.poll(a, limit=2)
    assert [e["id"] for e in page["events"]] == [e1["id"], e2["id"]]
    assert page["has_more"] is True and page["next_cursor"] == e2["id"]
    assert page["events"][0]["source"] == {"kind": "client", "client": "agent-b"}
    assert page["events"][1]["direct"] is True and page["events"][1]["source"] == {"kind": "core"}
    page2 = await svc.poll(a, cursor=page["next_cursor"])
    assert [e["id"] for e in page2["events"]] == [e3["id"]]
    assert page2["has_more"] is False and page2["next_cursor"] == e3["id"]
    # Reconnect catch-up from a stored cursor is idempotent.
    assert (await svc.poll(a, cursor=e1["id"]))["events"] == page["events"][1:] + page2["events"]

    # Client B never sees A's direct events, but its cursor still advances past them.
    pb = await svc.poll(b)
    assert [e["id"] for e in pb["events"]] == [e1["id"], e3["id"]]
    assert pb["next_cursor"] == e3["id"]

    # Untrusted clients get no broadcasts, only events addressed to them.
    assert (await svc.poll(u))["events"] == []
    e4 = await svc.append(principal_id=p_id, space_id=s_id, topic="approval.decided",
                          audience_client_id=u.client_id)
    assert [e["id"] for e in (await svc.poll(u))["events"]] == [e4["id"]]

    # Topic filters: exact + prefix; empty filtered page advances the cursor to head.
    filt = await svc.poll(a, topics=["build.*"])
    assert [e["topic"] for e in filt["events"]] == ["build.done", "build.failed"]
    none = await svc.poll(a, cursor=e3["id"], topics=["build.*"])
    assert none["events"] == [] and none["next_cursor"] == e4["id"]

    # Long-poll wakes on append.
    cursor = (await svc.poll(a))["next_cursor"]
    waiter = asyncio.create_task(svc.poll(a, cursor=cursor, wait_s=5))
    await asyncio.sleep(0.1)
    assert not waiter.done()
    e5 = await svc.append(principal_id=p_id, space_id=s_id, topic="build.done")
    got = await asyncio.wait_for(waiter, timeout=3)
    assert [e["id"] for e in got["events"]] == [e5["id"]]

    for bad in ({"cursor": "abc"}, {"cursor": -1}, {"topics": ["Bad Topic"]}):
        try:
            await svc.poll(a, **bad)
        except ChannelError:
            continue
        raise AssertionError(f"expected ChannelError for {bad}")
    try:
        await svc.append(principal_id=p_id, space_id=s_id, topic="x", payload={"blob": "x" * 9000})
    except ChannelError:
        pass
    else:
        raise AssertionError("oversized payload accepted")
    await svc.drain()


async def test_concurrent_appends_keep_cursor_order(db_pool) -> None:
    init, a, _, _ = await _setup(db_pool)
    svc = ChannelService(db_pool, secret_key=SECRET)
    await asyncio.gather(*[
        svc.append(principal_id=init["principal"]["id"], space_id=init["space"]["id"], topic="t", payload={"i": i})
        for i in range(20)
    ])
    seen: list[int] = []
    cursor = "0"
    while True:
        page = await svc.poll(a, cursor=cursor, limit=7)
        seen.extend(int(e["id"]) for e in page["events"])
        cursor = page["next_cursor"]
        if not page["has_more"]:
            break
    assert seen == sorted(seen) and len(seen) == 20
    await svc.drain()


async def test_subscription_crud_isolation_and_push(db_pool) -> None:
    init, a, b, u = await _setup(db_pool)
    deliveries: list[tuple[str, bytes, dict[str, str]]] = []

    async def fake_sender(url: str, body: bytes, headers: dict[str, str]) -> int:
        deliveries.append((url, body, headers))
        return 204

    svc = ChannelService(db_pool, secret_key=SECRET, webhook_sender=fake_sender)
    p_id, s_id = init["principal"]["id"], init["space"]["id"]

    sub_a = await svc.subscribe(a, topic="build.*")
    hook = await svc.subscribe(a, topic="approval.decided", target="webhook", url="https://hooks.example.test/zos")
    assert "secret" not in sub_a and len(hook["secret"]) == 64
    sub_u = await svc.subscribe(u, topic="*")

    assert [s["id"] for s in await svc.list_subscriptions(a)] == [sub_a["id"], hook["id"]]
    assert "secret" not in (await svc.list_subscriptions(a))[1]
    assert await svc.list_subscriptions(b) == []
    # B cannot remove A's subscription.
    assert await svc.unsubscribe(b, sub_a["id"]) is False
    assert len(await svc.list_subscriptions(a)) == 2

    for bad in ({"topic": "x", "target": "webhook", "url": "http://insecure.test/"},
                {"topic": "x", "target": "webhook", "url": "https://u:p@h.test/"},
                {"topic": "Bad!"},
                {"topic": "x", "target": "inbox"}):
        try:
            await svc.subscribe(a, **bad)
        except ChannelError:
            continue
        raise AssertionError(f"expected ChannelError for {bad}")

    conn_a, conn_b, conn_u = FakeConn(), FakeConn(), FakeConn()
    svc.register_connection(a.client_id, conn_a)
    svc.register_connection(b.client_id, conn_b)
    svc.register_connection(u.client_id, conn_u)

    # Broadcast build event: A (session sub) is notified; B has no sub; untrusted U gets no broadcasts.
    await svc.append(principal_id=p_id, space_id=s_id, topic="build.done")
    await svc.drain()
    assert conn_a.uris == ["zos://channels/events"]
    assert conn_b.uris == [] and conn_u.uris == []
    assert deliveries == []

    # Direct approval event for A: webhook fires with a verifiable signature.
    ev = await svc.append(principal_id=p_id, space_id=s_id, topic="approval.decided",
                          audience_client_id=a.client_id, payload={"approval_id": "x1"})
    await svc.drain()
    assert len(deliveries) == 1
    url, body, headers = deliveries[0]
    assert url == "https://hooks.example.test/zos"
    expected = hmac.new(hook["secret"].encode(), body, hashlib.sha256).hexdigest()
    assert headers["X-ZOS-Signature"] == f"sha256={expected}"
    assert headers["X-ZOS-Event-Id"] == ev["id"]
    assert json.loads(body)["event"]["payload"] == {"approval_id": "x1"}
    listed = {s["id"]: s for s in await svc.list_subscriptions(a)}
    assert "last_delivery_at" in listed[hook["id"]] and "last_error" not in listed[hook["id"]]

    # Direct event to U reaches U's session even though it is untrusted.
    await svc.append(principal_id=p_id, space_id=s_id, topic="approval.decided", audience_client_id=u.client_id)
    await svc.drain()
    assert conn_u.uris == ["zos://channels/events"]

    # Unsubscribe stops delivery; unregistered connections are dropped.
    assert await svc.unsubscribe(a, sub_a["id"]) is True
    assert await svc.unsubscribe(a, sub_a["id"]) is False
    svc.unregister_connection(a.client_id, conn_a)
    await svc.append(principal_id=p_id, space_id=s_id, topic="build.done")
    await svc.drain()
    assert conn_a.uris == ["zos://channels/events"]
    assert sub_u["topic"] == "*"


async def test_router_tiers_visibility_and_reserved_topics(db_pool) -> None:
    """channels_* go through the router: core-pinned tiers, untrusted clamp, audit."""
    _init, a, _, u = await _setup(db_pool)
    svc = ChannelService(db_pool, secret_key=SECRET)
    registry = ProviderRegistry()
    registry.register(ChannelsProvider(svc))
    from zos.audit import DatabaseAuditRecorder
    from zos.policy import DatabasePolicyEvaluator

    router = ToolRouter(
        registry,
        load_policy_snapshot=DatabasePolicyEvaluator(db_pool).load_snapshot,
        record_audit=DatabaseAuditRecorder(db_pool).record_tool_call,
    )
    owner_tools = {t.name: t for t in await router.list_tools(a)}
    assert {"channels_poll", "channels_publish", "channels_subscribe", "channels_webhook_add",
            "channels_subscriptions_list", "channels_unsubscribe"} <= set(owner_tools)
    assert owner_tools["channels_poll"].annotations.read_only_hint is True
    assert owner_tools["channels_webhook_add"].annotations.open_world_hint is True  # external tier
    # Untrusted: external webhook_add is hidden at visibility.
    untrusted_tools = {t.name for t in await router.list_tools(u)}
    assert "channels_webhook_add" not in untrusted_tools and "channels_poll" in untrusted_tools

    # webhook_add requires approval -> no confirmation handler -> denied, nothing stored.
    res = await router.call_tool("channels_webhook_add", {"topic": "x", "url": "https://h.test/"}, a)
    assert res.is_error and "Approval required" in res.content[0].text
    assert await svc.list_subscriptions(a) == []

    res = await router.call_tool("channels_publish", {"topic": "approval.decided", "payload": {}}, a)
    assert res.is_error and "reserved" in res.content[0].text
    res = await router.call_tool("channels_publish", {"topic": "notes.added", "payload": {"k": 1}}, a)
    assert not res.is_error
    res = await router.call_tool("channels_poll", {"topics": ["notes.*"]}, a)
    data = json.loads(res.content[0].text)
    assert [e["topic"] for e in data["events"]] == ["notes.added"]

    async with db_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT tool, decision, outcome FROM events WHERE type = 'tool.called' ORDER BY id"
        )
        rows = [(r["tool"], r["decision"], r["outcome"]) for r in await cur.fetchall()]
    assert ("channels_webhook_add", "require_approval", "denied") in rows
    assert ("channels_poll", "allow", "ok") in rows
    await svc.drain()


def _approval_id(text: str) -> str:
    m = re.search(r"/admin/approvals/([A-Za-z0-9_-]+)", text)
    assert m is not None, text
    return m.group(1)


async def test_approval_timeout_then_decided_event_then_exact_retry(db_pool) -> None:
    init = await init_principal_and_space(db_pool, principal_slug="owner")
    p_id, s_id = init["principal"]["id"], init["space"]["id"]
    client = await create_bearer_client(db_pool, principal_id=p_id, space_id=s_id, name="phone-claude")
    other = await create_bearer_client(db_pool, principal_id=p_id, space_id=s_id, name="codex")

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    provider = FakeExternalShellProvider()
    cfg = Settings(
        database_url=get_test_database_url(),
        zos_base_url=base_url,
        zos_secret_key=generate_secret_key(),
        approval_wait_seconds=0.2,
    )
    app = create_app(cfg, extra_providers=[provider], run_migrations_on_startup=False)
    runtime = app.state.zos

    async def session(token: str):
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"})
        return http, streamable_http_client(f"{base_url}/mcp", http_client=http)

    async with run_asgi_server(app, port=port):
        http_a, transport_a = await session(client["token"])
        http_b, transport_b = await session(other["token"])
        async with (
            http_a, http_b,
            transport_a as (ra, wa), ClientSession(ra, wa) as sess,
            transport_b as (rb, wb), ClientSession(rb, wb) as sess_b,
        ):
            await sess.initialize()
            await sess_b.initialize()
            tools = {t.name for t in (await sess.list_tools()).tools}
            assert "channels_poll" in tools

            sub = await sess.call_tool("channels_subscribe", {"topic": "approval.*"})
            assert not sub.is_error
            # Live MCP sessions are registered for push, keyed by authenticated client.
            assert client["client"]["id"] in runtime.channels._connections

            # 1. Call times out into the approval-link path, with a poll hint.
            pending = await sess.call_tool("demo_run", {"cmd": "deploy"})
            assert pending.is_error
            text = pending.content[0].text
            assert "Approval pending" in text and "channels_poll" in text
            approval_id = _approval_id(text)
            assert approval_id in text.split("channels_poll", 1)[1]
            hint = json.loads(re.search(r"channels_poll with (\{.*?\}) and", text).group(1))
            assert hint["topics"] == ["approval.decided"]
            assert provider.calls == []

            # 2. Agent long-polls; owner approves out of band; event arrives.
            poll_task = asyncio.create_task(
                sess.call_tool("channels_poll", {"cursor": hint["cursor"], "topics": ["approval.decided"],
                                                 "wait_s": 10})
            )
            await asyncio.sleep(0.3)
            assert not poll_task.done()
            await runtime.approval_manager.decide(approval_id, approve=True)
            polled = await asyncio.wait_for(poll_task, timeout=5)
            data = json.loads(polled.content[0].text)
            assert len(data["events"]) == 1
            ev = data["events"][0]
            assert ev["topic"] == "approval.decided" and ev["direct"] is True
            assert ev["payload"]["approval_id"] == approval_id
            assert ev["payload"]["outcome"] == "approved"
            assert ev["payload"]["tool"] == "demo_run"
            # Payload never carries raw args.
            assert "deploy" not in json.dumps(ev["payload"])

            # The other client never sees it.
            other_poll = json.loads((await sess_b.call_tool("channels_poll", {})).content[0].text)
            assert other_poll["events"] == []

            # 3. Exact retry consumes the approval and executes once.
            done = await sess.call_tool("demo_run", {"cmd": "deploy"})
            assert not done.is_error and done.content[0].text == "ran:deploy"
            assert provider.calls == [{"cmd": "deploy"}]

            # 4. Denied path emits outcome=denied.
            pending2 = await sess.call_tool("demo_run", {"cmd": "rm"})
            approval2 = _approval_id(pending2.content[0].text)
            await runtime.approval_manager.decide(approval2, approve=False)
            data2 = json.loads((await sess.call_tool(
                "channels_poll", {"cursor": data["next_cursor"], "topics": ["approval.*"]}
            )).content[0].text)
            assert [e["payload"]["outcome"] for e in data2["events"]] == ["denied"]

        await runtime.channels.drain()
