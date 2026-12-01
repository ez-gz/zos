"""Catalog installation, routed app files and document operations."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx2
import mcp_types as types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from tests.conftest import get_test_database_url
from tests.e2e.helpers import free_port, run_asgi_server
from tests.e2e.module_host import InProcessModuleHost
from zos.admin_service import AdminService
from zos.app import create_app
from zos.config import Settings
from zos.db.queries import create_bearer_client, init_principal_and_space
from zos.vault import generate_secret_key

APPS_SRC_DIR = Path(__file__).resolve().parents[2] / "modules" / "apps" / "src"


def _import_apps_module() -> tuple[Any, Any, Any]:
    src = str(APPS_SRC_DIR)
    if src not in sys.path:
        sys.path.insert(0, src)
    from zos_apps.mcp_server import create_mcp_app
    from zos_apps.store import AppStore, create_pool

    return create_pool, AppStore, create_mcp_app


async def test_apps_module_catalog_install_lists_tools_tiers_and_round_trips(db_pool) -> None:
    """Install the catalog module and verify the eight routed tools and their tiers."""
    async with db_pool.connection() as conn:
        await conn.execute("DROP SCHEMA IF EXISTS mod_apps CASCADE")
        await conn.commit()

    init = await init_principal_and_space(db_pool, principal_slug="owner")
    p_id = init["principal"]["id"]
    s_id = init["space"]["id"]

    client = await create_bearer_client(
        db_pool,
        principal_id=p_id,
        space_id=s_id,
        name="Claude",
        trust_ceiling="owner",
    )

    host = InProcessModuleHost(_import_apps_module)
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    cfg = Settings(
        database_url=get_test_database_url(),
        zos_base_url=base_url,
        zos_secret_key=generate_secret_key(),
    )
    app = create_app(cfg, run_migrations_on_startup=False, module_host=host)

    try:
        async with run_asgi_server(app, port=port):
            runtime = app.state.zos
            await runtime.module_manager.install("apps", wait_ready=True)
            try:
                read_tools = ("apps_list", "apps_get", "apps_describe", "apps_data_get", "apps_data_query")
                write_tools = ("apps_write", "apps_delete", "apps_data_put", "apps_data_delete")
                list_changed_events: list[int] = []

                async def on_msg(msg: Any) -> None:
                    if isinstance(msg, types.ToolListChangedNotification):
                        list_changed_events.append(len(list_changed_events) + 1)

                http_c = httpx2.AsyncClient(headers={"Authorization": f"Bearer {client['token']}"})
                async with (
                    http_c,
                    streamable_http_client(f"{base_url}/mcp", http_client=http_c) as (r, w),
                    ClientSession(r, w, message_handler=on_msg) as sess,
                ):
                    await sess.initialize()
                    listed = await sess.list_tools()
                    by_name = {t.name: t for t in listed.tools}

                    expected_tools = set(read_tools) | set(write_tools)
                    assert expected_tools.issubset(by_name)
                    assert "apps_describe" in (by_name["apps_list"].description or "")
                    assert "apps_describe" in (by_name["apps_get"].description or "")

                    for rt in read_tools:
                        assert by_name[rt].annotations.read_only_hint is True
                    for wt in write_tools:
                        assert by_name[wt].annotations.read_only_hint is False
                        assert by_name[wt].annotations.open_world_hint is False

                    async def call(name, args):
                        result = await sess.call_tool(name, args)
                        assert not result.is_error, result.content
                        return json.loads(result.content[0].text)

                    # 1. App with no manifest keeps working unchanged
                    created = await call(
                        "apps_write",
                        {
                            "name": "tracker",
                            "files": [{"path": "index.html", "content": "<h1>Tracker</h1>"}],
                        },
                    )
                    assert created["url"] == "/admin/m/apps/tracker/"
                    assert (await call("apps_get", {"name": "tracker", "path": "index.html"}))[
                        "content"
                    ] == "<h1>Tracker</h1>"
                    await call(
                        "apps_data_put",
                        {
                            "name": "tracker",
                            "collection": "items",
                            "id": "1",
                            "doc": {"done": True},
                        },
                    )
                    page = await call(
                        "apps_data_query",
                        {"name": "tracker", "collection": "items", "where": {"done": True}},
                    )
                    assert page["documents"] == [{"id": "1", "doc": {"done": True}}]
                    plain_desc = await call("apps_describe", {"name": "tracker"})
                    assert plain_desc["manifest"] is None
                    assert plain_desc["collections"] == [
                        {"collection": "items", "count": 1, "description": "", "has_schema": False}
                    ]

                    # 2. App with zos-app.json exposes dynamic tools, fires tools/list_changed,
                    # and gets dynamic read/write tiers via `[tiers] dynamic = "hints"`.
                    shop_manifest = {
                        "collections": {
                            "items": {
                                "description": "Grocery items",
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string", "minLength": 1},
                                        "checked": {"type": "boolean"},
                                    },
                                    "required": ["name", "checked"],
                                    "additionalProperties": False,
                                },
                            }
                        },
                        "actions": [
                            {
                                "name": "add_item",
                                "description": "Add a grocery item",
                                "op": "put",
                                "collection": "items",
                                "id": "$uuid",
                                "defaults": {"checked": False},
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"name": {"type": "string", "minLength": 1}},
                                    "required": ["name"],
                                    "additionalProperties": False,
                                },
                            },
                            {
                                "name": "list_items",
                                "description": "List grocery items",
                                "op": "query",
                                "collection": "items",
                                "where": ["checked"],
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"checked": {"type": "boolean"}},
                                    "additionalProperties": False,
                                },
                            },
                            {
                                "name": "check_item",
                                "description": "Check off an item",
                                "op": "merge",
                                "collection": "items",
                                "id": "id",
                                "doc": ["checked"],
                                "input_schema": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string", "minLength": 1},
                                        "checked": {"type": "boolean"},
                                    },
                                    "required": ["id", "checked"],
                                    "additionalProperties": False,
                                },
                            },
                            {
                                "name": "remove_item",
                                "description": "Remove an item",
                                "op": "delete",
                                "collection": "items",
                                "id": "id",
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"id": {"type": "string", "minLength": 1}},
                                    "required": ["id"],
                                    "additionalProperties": False,
                                },
                            },
                        ],
                    }

                    prev_changes = len(list_changed_events)
                    await call(
                        "apps_write",
                        {
                            "name": "shop",
                            "title": "Shopping List",
                            "files": [
                                {"path": "index.html", "content": "<h1>Shop</h1>"},
                                {"path": "zos-app.json", "content": json.dumps(shop_manifest)},
                            ],
                        },
                    )

                    # Core forwards module tools/list_changed to downstream client
                    for _ in range(100):
                        if len(list_changed_events) > prev_changes:
                            break
                        await asyncio.sleep(0.05)
                    assert len(list_changed_events) > prev_changes

                    tools_after = {t.name: t for t in (await sess.list_tools()).tools}
                    assert "apps_shop_add_item" in tools_after
                    assert "apps_shop_list_items" in tools_after
                    assert tools_after["apps_shop_add_item"].description == (
                        "[app: Shopping List, agent-built] Add a grocery item"
                    )
                    # Dynamic tiers: read -> read, write -> write (never external!)
                    assert tools_after["apps_shop_list_items"].annotations.read_only_hint is True
                    assert tools_after["apps_shop_add_item"].annotations.read_only_hint is False
                    assert tools_after["apps_shop_add_item"].annotations.open_world_hint is False
                    assert tools_after["apps_shop_remove_item"].annotations.destructive_hint is True

                    # Verify DB tool_tiers rows written from hints
                    async with db_pool.connection() as conn:
                        cur = await conn.execute(
                            "SELECT tool_pattern, tier FROM tool_tiers WHERE principal_id = %s",
                            (p_id,),
                        )
                        tier_rows = {r["tool_pattern"]: r["tier"] for r in await cur.fetchall()}
                    assert tier_rows["apps_shop_list_items"] == "read"
                    assert tier_rows["apps_shop_add_item"] == "write"
                    assert tier_rows["apps_shop_check_item"] == "write"
                    assert tier_rows["apps_shop_remove_item"] == "write"

                    # Round-trip the generated action tools through ZOS core
                    added = await call("apps_shop_add_item", {"name": "Apples"})
                    item_id = added["id"]
                    assert added["doc"] == {"name": "Apples", "checked": False}
                    items_page = await call("apps_shop_list_items", {"checked": False})
                    assert [d["id"] for d in items_page["documents"]] == [item_id]
                    await call("apps_shop_check_item", {"id": item_id, "checked": True})
                    assert (await call("apps_shop_remove_item", {"id": item_id})) == {"deleted": True}

                    # 3. Owner tier override on apps_shop_add_item MUST survive action removal & re-add,
                    # while hint-managed apps_shop_list_items IS pruned on removal.
                    await AdminService(db_pool).set_tool_tier(
                        pattern="apps_shop_add_item", tier="external"
                    )
                    prev_changes = len(list_changed_events)
                    await call(
                        "apps_write",
                        {"name": "shop", "delete_paths": ["zos-app.json"]},
                    )
                    for _ in range(100):
                        if len(list_changed_events) > prev_changes:
                            break
                        await asyncio.sleep(0.05)
                    assert len(list_changed_events) > prev_changes

                    async with db_pool.connection() as conn:
                        cur = await conn.execute(
                            "SELECT tool_pattern, tier FROM tool_tiers WHERE principal_id = %s",
                            (p_id,),
                        )
                        tiers_after_remove = {r["tool_pattern"]: r["tier"] for r in await cur.fetchall()}
                    # Hint-managed row pruned cleanly; owner override survived!
                    assert "apps_shop_list_items" not in tiers_after_remove
                    assert tiers_after_remove["apps_shop_add_item"] == "external"

                    # Re-add manifest -> owner's 'external' override STILL survives!
                    prev_changes = len(list_changed_events)
                    await call(
                        "apps_write",
                        {
                            "name": "shop",
                            "files": [{"path": "zos-app.json", "content": json.dumps(shop_manifest)}],
                        },
                    )
                    for _ in range(100):
                        if len(list_changed_events) > prev_changes:
                            break
                        await asyncio.sleep(0.05)

                    async with db_pool.connection() as conn:
                        cur = await conn.execute(
                            "SELECT tool_pattern, tier FROM tool_tiers WHERE principal_id = %s",
                            (p_id,),
                        )
                        tiers_after_readd = {r["tool_pattern"]: r["tier"] for r in await cur.fetchall()}
                    assert tiers_after_readd["apps_shop_list_items"] == "read"
                    assert tiers_after_readd["apps_shop_add_item"] == "external"
            finally:
                await runtime.module_manager.uninstall("apps", purge=True)
    finally:
        await host.remove("apps")
