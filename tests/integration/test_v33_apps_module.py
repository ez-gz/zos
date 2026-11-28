"""Catalog installation, routed app files and document operations."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from tests.conftest import get_test_database_url
from tests.e2e.helpers import free_port, run_asgi_server
from tests.e2e.module_host import InProcessModuleHost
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
                read_tools = ("apps_list", "apps_get", "apps_data_get", "apps_data_query")
                write_tools = ("apps_write", "apps_delete", "apps_data_put", "apps_data_delete")
                http_c = httpx2.AsyncClient(headers={"Authorization": f"Bearer {client['token']}"})
                async with (
                    http_c,
                    streamable_http_client(f"{base_url}/mcp", http_client=http_c) as (r, w),
                    ClientSession(r, w) as sess,
                ):
                    await sess.initialize()
                    listed = await sess.list_tools()
                    by_name = {t.name: t for t in listed.tools}

                    expected_tools = set(read_tools) | set(write_tools)
                    assert expected_tools.issubset(by_name)

                    for rt in read_tools:
                        assert by_name[rt].annotations.read_only_hint is True
                    for wt in write_tools:
                        assert by_name[wt].annotations.read_only_hint is False
                        assert by_name[wt].annotations.open_world_hint is False

                    async def call(name, args):
                        result = await sess.call_tool(name, args)
                        assert not result.is_error, result.content
                        return json.loads(result.content[0].text)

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
            finally:
                await runtime.module_manager.uninstall("apps", purge=True)
    finally:
        await host.remove("apps")
