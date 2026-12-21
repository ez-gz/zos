"""Integration tests for ZGO1: general module connection status hook on the /admin Apps grid."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
from argon2 import PasswordHasher
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from tests.conftest import get_test_database_url
from tests.e2e.helpers import free_port, run_asgi_server
from zos.app import create_app
from zos.config import Settings
from zos.db.queries import init_principal_and_space
from zos.modules import InstalledModule, ModuleRuntimeStatus
from zos.vault import generate_secret_key

DIGEST = "b" * 64


class _StubMultiHost:
    """Stub ModuleHost returning per-slug MCP/UI URLs for test modules."""

    kind = "docker"

    def __init__(self, endpoints: dict[str, tuple[str, str]]) -> None:
        self.endpoints = endpoints

    async def install(
        self, manifest: Any, config: dict[str, str], *, env: dict[str, str]
    ) -> InstalledModule:
        mcp_url, ui_url = self.endpoints[manifest.slug]
        return InstalledModule(
            mcp_url=mcp_url,
            ui_url=ui_url,
            image_pin=manifest.runtime.image or f"built:{manifest.slug}",
            host="docker",
        )

    async def upgrade(
        self, slug: str, manifest: Any, config: dict[str, str], *, env: dict[str, str]
    ) -> InstalledModule:
        return await self.install(manifest, config, env=env)

    async def start(self, slug: str) -> None:
        return None

    async def stop(self, slug: str) -> None:
        return None

    async def uninstall(self, slug: str, *, purge: bool = False) -> None:
        return None

    async def status(self, slug: str) -> ModuleRuntimeStatus:
        return ModuleRuntimeStatus(host="docker", state="running")


def _write_manifest(modules_dir: Path, slug: str, title: str) -> None:
    (modules_dir / f"{slug}.toml").write_text(
        f"""
manifest_version = 2
slug = "{slug}"
name = "{title}"
version = "0.1.0"
description = "Test module {slug}"

[runtime]
kind = "container"
image = "ghcr.io/example/{slug}@sha256:{DIGEST}"
mcp_port = 8081
ui_port = 8082

[ui]
title = "{title}"
""",
        encoding="utf-8",
    )


def _extract_tile_html(page_html: str, href: str) -> str:
    pattern = rf'<a class="tile" href="{re.escape(href)}">.*?</a>'
    m = re.search(pattern, page_html, re.DOTALL)
    assert m is not None, f"Tile for {href} not found in overview HTML"
    return m.group(0)


async def test_zgo1_admin_apps_grid_uses_module_connection_status_hook(
    db_pool: Any, tmp_path: Path
) -> None:
    """Admin Apps grid renders connected (green), not_connected (grey), needs_reauth (red),
    and falls back to online/offline status for modules that do not report connection status.
    """
    db_url = get_test_database_url()
    await init_principal_and_space(db_pool, principal_slug="owner")

    modules_dir = tmp_path / "mods"
    modules_dir.mkdir(parents=True, exist_ok=True)
    _write_manifest(modules_dir, "fakeconn", "Fake Connector")
    _write_manifest(modules_dir, "plainmod", "Plain Module")
    _write_manifest(modules_dir, "offmod", "Offline Module")

    # Mutable state returned by fakeconn's /healthz
    conn_state: dict[str, Any] = {"connection": {"status": "not_connected"}}

    async def fakeconn_healthz(_req: Request) -> JSONResponse:
        body: dict[str, Any] = {"ok": True, "module": "fakeconn", "service": "ui"}
        if "connection" in conn_state:
            body["connection"] = conn_state["connection"]
        return JSONResponse(body)

    fakeconn_ui = Starlette(routes=[Route("/healthz", fakeconn_healthz, methods=["GET"])])
    # Plain module returns standard /healthz without any `connection` key (like memory/inbox)
    plain_ui = Starlette(
        routes=[Route("/healthz", lambda _r: JSONResponse({"ok": True, "service": "ui"}), methods=["GET"])]
    )
    # Also test a broken/non-JSON /healthz degrades gracefully later by switching plain_ui? We test separately below.

    fakeconn_port = free_port()
    plain_port = free_port()
    off_port = free_port()

    owner_pw = "owner-zgo1-secret"
    cfg = Settings(
        database_url=db_url,
        zos_base_url="http://localhost:8787",
        zos_secret_key=generate_secret_key(),
        zos_owner_password_hash=PasswordHasher().hash(owner_pw),
        modules_catalog_dir=modules_dir,
    )
    fake_host = _StubMultiHost(
        {
            "fakeconn": (f"http://127.0.0.1:{free_port()}/mcp", f"http://127.0.0.1:{fakeconn_port}"),
            "plainmod": (f"http://127.0.0.1:{free_port()}/mcp", f"http://127.0.0.1:{plain_port}"),
            "offmod": (f"http://127.0.0.1:{free_port()}/mcp", f"http://127.0.0.1:{off_port}"),
        }
    )
    app = create_app(cfg, module_host=fake_host)

    async with (
        run_asgi_server(fakeconn_ui, port=fakeconn_port),
        run_asgi_server(plain_ui, port=plain_port),
        app.router.lifespan_context(app),
    ):
        rt = app.state.zos
        await rt.module_manager.install("fakeconn", wait_ready=False)
        await rt.module_manager.install("plainmod", wait_ready=False)
        await rt.module_manager.install("offmod", wait_ready=False)

        # Mark fakeconn and plainmod online (just like running containers); leave offmod offline
        for slug in ("fakeconn", "plainmod"):
            prov = rt.upstream_manager.get_provider(slug)
            assert prov is not None
            prov._last_connect_ok = True
            prov._session = object()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost:8787",
            follow_redirects=False,
        ) as client:
            r_login = await client.post("/admin/login", data={"passphrase": owner_pw})
            assert r_login.status_code == 303

            # 1. not_connected -> grey "Not connected" badge (NOT green dot)
            r1 = await client.get("/admin")
            assert r1.status_code == 200
            tile_fc_1 = _extract_tile_html(r1.text, "/admin/m/fakeconn/")
            assert "Not connected" in tile_fc_1
            assert "badge-muted" in tile_fc_1
            assert 'class="dot on"' not in tile_fc_1

            # plainmod (no connection key) -> keeps existing green online dot
            tile_plain = _extract_tile_html(r1.text, "/admin/m/plainmod/")
            assert 'class="dot on"' in tile_plain
            assert "Not connected" not in tile_plain
            assert "Needs re-auth" not in tile_plain

            # offmod (offline) -> keeps grey offline dot
            tile_off = _extract_tile_html(r1.text, "/admin/m/offmod/")
            assert 'class="dot"' in tile_off
            assert 'class="dot on"' not in tile_off

            # 2. needs_reauth -> red "Needs re-auth" badge (NOT green dot)
            conn_state["connection"] = {"status": "needs_reauth", "detail": "invalid_grant"}
            r2 = await client.get("/admin")
            assert r2.status_code == 200
            tile_fc_2 = _extract_tile_html(r2.text, "/admin/m/fakeconn/")
            assert "Needs re-auth" in tile_fc_2
            assert "badge-err" in tile_fc_2
            assert 'class="dot on"' not in tile_fc_2

            # 3. connected -> green dot (no Not connected / Needs re-auth badge)
            conn_state["connection"] = {"status": "connected"}
            r3 = await client.get("/admin")
            assert r3.status_code == 200
            tile_fc_3 = _extract_tile_html(r3.text, "/admin/m/fakeconn/")
            assert 'class="dot on"' in tile_fc_3
            assert "Not connected" not in tile_fc_3
            assert "Needs re-auth" not in tile_fc_3

            # 4. Unknown/malformed status degrades gracefully to online green dot
            conn_state["connection"] = {"status": "bogus_status"}
            r4 = await client.get("/admin")
            assert r4.status_code == 200
            tile_fc_4 = _extract_tile_html(r4.text, "/admin/m/fakeconn/")
            assert 'class="dot on"' in tile_fc_4


async def test_zgo1_probe_handles_non_json_or_unreachable_healthz(
    db_pool: Any, tmp_path: Path
) -> None:
    """Plain-text or unreachable module /healthz never breaks /admin Overview."""
    db_url = get_test_database_url()
    await init_principal_and_space(db_pool, principal_slug="owner")

    modules_dir = tmp_path / "mods"
    modules_dir.mkdir(parents=True, exist_ok=True)
    _write_manifest(modules_dir, "textmod", "Text Health")

    text_ui = Starlette(routes=[Route("/healthz", lambda _r: PlainTextResponse("ok"), methods=["GET"])])
    text_port = free_port()

    owner_pw = "owner-zgo1-fallback"
    cfg = Settings(
        database_url=db_url,
        zos_base_url="http://localhost:8787",
        zos_secret_key=generate_secret_key(),
        zos_owner_password_hash=PasswordHasher().hash(owner_pw),
        modules_catalog_dir=modules_dir,
    )
    fake_host = _StubMultiHost(
        {"textmod": (f"http://127.0.0.1:{free_port()}/mcp", f"http://127.0.0.1:{text_port}")}
    )
    app = create_app(cfg, module_host=fake_host)

    async with run_asgi_server(text_ui, port=text_port), app.router.lifespan_context(app):
        rt = app.state.zos
        await rt.module_manager.install("textmod", wait_ready=False)
        prov = rt.upstream_manager.get_provider("textmod")
        assert prov is not None
        prov._last_connect_ok = True
        prov._session = object()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost:8787",
            follow_redirects=False,
        ) as client:
            assert (await client.post("/admin/login", data={"passphrase": owner_pw})).status_code == 303
            r = await client.get("/admin")
            assert r.status_code == 200
            tile = _extract_tile_html(r.text, "/admin/m/textmod/")
            assert 'class="dot on"' in tile


async def test_zgd1_gdrive_catalog_manifest_status_dot_on_admin_grid(db_pool: Any) -> None:
    """Installing the checked-in `gdrive` manifest wires `/admin/m/gdrive/` onto the Apps grid
    with the ZGO1 status hook (`not_connected` -> `connected` -> `needs_reauth`).
    """
    db_url = get_test_database_url()
    await init_principal_and_space(db_pool, principal_slug="owner")

    conn_state: dict[str, Any] = {"status": "not_connected"}

    async def gdrive_healthz(_req: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "module": "gdrive", "service": "ui", "connection": conn_state})

    gdrive_ui = Starlette(routes=[Route("/healthz", gdrive_healthz, methods=["GET"])])
    gdrive_port = free_port()

    owner_pw = "owner-zgd1-grid"
    cfg = Settings(
        database_url=db_url,
        zos_base_url="http://localhost:8787",
        zos_secret_key=generate_secret_key(),
        zos_owner_password_hash=PasswordHasher().hash(owner_pw),
    )
    fake_host = _StubMultiHost(
        {"gdrive": (f"http://127.0.0.1:{free_port()}/mcp", f"http://127.0.0.1:{gdrive_port}")}
    )
    app = create_app(cfg, module_host=fake_host)

    async with run_asgi_server(gdrive_ui, port=gdrive_port), app.router.lifespan_context(app):
        rt = app.state.zos
        await rt.module_manager.install(
            "gdrive",
            config_values={"GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "csec"},
            wait_ready=False,
        )
        prov = rt.upstream_manager.get_provider("gdrive")
        assert prov is not None
        prov._last_connect_ok = True
        prov._session = object()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost:8787",
            follow_redirects=False,
        ) as client:
            assert (await client.post("/admin/login", data={"passphrase": owner_pw})).status_code == 303

            # Not connected -> grey badge
            r1 = await client.get("/admin")
            tile1 = _extract_tile_html(r1.text, "/admin/m/gdrive/")
            assert "Google Drive" in tile1
            assert "Not connected" in tile1
            assert 'class="dot on"' not in tile1

            # Connected -> green dot
            conn_state.clear()
            conn_state["status"] = "connected"
            r2 = await client.get("/admin")
            tile2 = _extract_tile_html(r2.text, "/admin/m/gdrive/")
            assert 'class="dot on"' in tile2

            # Needs re-auth -> red badge
            conn_state["status"] = "needs_reauth"
            conn_state["detail"] = "invalid_grant"
            r3 = await client.get("/admin")
            tile3 = _extract_tile_html(r3.text, "/admin/m/gdrive/")
            assert "Needs re-auth" in tile3
            assert "badge-err" in tile3
