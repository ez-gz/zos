"""M8.2 tests for MCP server InitializeResult `instructions` and ZOS_INSTRUCTIONS_FILE override."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from typer.testing import CliRunner

from tests.conftest import get_test_database_url
from tests.e2e.helpers import free_port, run_asgi_server
from zos.app import create_app
from zos.cli import app as cli_app
from zos.config import Settings
from zos.db.queries import create_bearer_client, get_owner_display_name, init_principal_and_space
from zos.instructions import DEFAULT_MCP_INSTRUCTIONS, default_mcp_instructions


@pytest.mark.parametrize(
    ("display_name", "owner_phrase"),
    [("Ada Lovelace", "Ada Lovelace's"), ("", "the owner's")],
)
async def test_mcp_initialize_returns_default_instructions(
    db_pool, display_name: str, owner_phrase: str
) -> None:
    assert len(DEFAULT_MCP_INSTRUCTIONS) < 1200

    init = await init_principal_and_space(
        db_pool, principal_slug="owner", display_name=display_name
    )
    client_rec = await create_bearer_client(
        db_pool,
        principal_id=init["principal"]["id"],
        space_id=init["space"]["id"],
        name="inst-client",
    )

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    app = create_app(
        Settings(database_url=get_test_database_url(), zos_base_url=base),
        run_migrations_on_startup=False,
    )

    async with run_asgi_server(app, port=port):
        http_c = httpx2.AsyncClient(headers={"Authorization": f"Bearer {client_rec['token']}"})
        async with (
            http_c,
            streamable_http_client(f"{base}/mcp", http_client=http_c) as (r, w),
            ClientSession(r, w) as sess,
        ):
            init_res = await sess.initialize()
            assert init_res.instructions == default_mcp_instructions(display_name)
            assert f"ZOS is {owner_phrase} personal context" in init_res.instructions
            assert init_res.instructions is not None
            assert len(init_res.instructions) < 1200
            for expected in ("memory_search", "memory_list", "memory_put", "external"):
                assert expected in init_res.instructions


async def test_mcp_initialize_respects_instructions_file_override(db_pool, tmp_path: Path) -> None:
    init = await init_principal_and_space(db_pool, principal_slug="owner")
    client_rec = await create_bearer_client(
        db_pool,
        principal_id=init["principal"]["id"],
        space_id=init["space"]["id"],
        name="inst-override-client",
    )

    custom_file = tmp_path / "custom-instructions.txt"
    custom_text = "Custom ZOS routing instructions for testing."
    custom_file.write_text(custom_text + "\n", encoding="utf-8")

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    app = create_app(
        Settings(
            database_url=get_test_database_url(),
            zos_base_url=base,
            instructions_file=str(custom_file),
        ),
        run_migrations_on_startup=False,
    )

    async with run_asgi_server(app, port=port):
        http_c = httpx2.AsyncClient(headers={"Authorization": f"Bearer {client_rec['token']}"})
        async with (
            http_c,
            streamable_http_client(f"{base}/mcp", http_client=http_c) as (r, w),
            ClientSession(r, w) as sess,
        ):
            init_res = await sess.initialize()
            assert init_res.instructions == custom_text


async def test_owner_rename_cli_updates_instructions_live_and_init_preserves_name(
    db_pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`zos owner rename` updates DB, audits `owner.renamed`, and updates live MCP instructions."""
    db_url = get_test_database_url()
    monkeypatch.setenv("DATABASE_URL", db_url)

    init = await init_principal_and_space(db_pool, principal_slug="owner", display_name="Owner")
    client_rec = await create_bearer_client(
        db_pool,
        principal_id=init["principal"]["id"],
        space_id=init["space"]["id"],
        name="rename-client",
    )

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    app = create_app(
        Settings(database_url=db_url, zos_base_url=base),
        run_migrations_on_startup=False,
    )
    runner = CliRunner()

    async with run_asgi_server(app, port=port):
        # 1. Rename via CLI while server is running (no restart)
        res = await asyncio.to_thread(runner.invoke, cli_app, ["owner", "rename", "Grace Hopper"])
        assert res.exit_code == 0, res.output
        assert "Grace Hopper" in res.output

        # Wait for LISTEN/NOTIFY live refresh
        for _ in range(60):
            if app.state.zos.mcp_server.instructions == default_mcp_instructions("Grace Hopper"):
                break
            await asyncio.sleep(0.05)
        assert app.state.zos.mcp_server.instructions == default_mcp_instructions("Grace Hopper")

        # 2. New MCP initialize sees updated instructions immediately without server restart
        http_c = httpx2.AsyncClient(headers={"Authorization": f"Bearer {client_rec['token']}"})
        async with (
            http_c,
            streamable_http_client(f"{base}/mcp", http_client=http_c) as (r, w),
            ClientSession(r, w) as sess,
        ):
            init_res = await sess.initialize()
            assert init_res.instructions == default_mcp_instructions("Grace Hopper")
            assert "ZOS is Grace Hopper's personal context" in init_res.instructions

        # 3. `zos owner show` prints the updated name, and blank rename is rejected
        res_show = await asyncio.to_thread(runner.invoke, cli_app, ["owner", "show"])
        assert res_show.exit_code == 0, res_show.output
        assert res_show.output.strip() == "Grace Hopper"

        res_blank = await asyncio.to_thread(runner.invoke, cli_app, ["owner", "rename", "   "])
        assert res_blank.exit_code == 2

        # 4. Re-running `zos init --principal owner` (without --display-name) preserves the custom name
        res_reinit = await asyncio.to_thread(runner.invoke, cli_app, ["init", "--principal", "owner"])
        assert res_reinit.exit_code == 0, res_reinit.output
        assert await get_owner_display_name(db_pool) == "Grace Hopper"

    # 5. Audit log recorded `owner.renamed`
    async with db_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT type, payload FROM events WHERE type = 'owner.renamed'"
        )
        ev = await cur.fetchone()
    assert ev is not None
    assert ev["payload"]["display_name"] == "Grace Hopper"
