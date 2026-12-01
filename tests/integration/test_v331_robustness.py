"""Regression tests for V331B robustness fixes across modules, providers, and approvals."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.conftest import get_test_database_url
from zos.admin_service import AdminService
from zos.auth.context import CallContext
from zos.catalog import (
    ConnectorTiersConfig,
    ModuleManifest,
    ModuleNetworkConfig,
    ModuleRuntimeConfig,
    ModuleStorageConfig,
)
from zos.config import Settings
from zos.db.queries import init_principal_and_space
from zos.modules import DockerModuleHost, InstalledModule, ModuleManager, ModuleRuntimeStatus
from zos.policy import ApprovalManager
from zos.providers.mcp_upstream import McpUpstreamProvider
from zos.providers.upstream_manager import UpstreamManager
from zos.router import ProviderRegistry, SessionTracker
from zos.vault import generate_secret_key

DIGEST = "d" * 64


def _sample_manifest(slug: str = "demo") -> ModuleManifest:
    return ModuleManifest(
        manifest_version=2,
        slug=slug,
        name="Demo",
        version="0.2.0",
        description="Demo module",
        runtime=ModuleRuntimeConfig(
            kind="container",
            image=f"ghcr.io/example/{slug}@sha256:{DIGEST}",
            build=None,
            mcp_port=8081,
            mcp_path="/mcp",
            ui_port=None,
        ),
        storage=ModuleStorageConfig(postgres=False, extensions=[]),
        network=ModuleNetworkConfig(egress=False),
        config=[],
        ui=None,
        tiers=ConnectorTiersConfig(default="read", patterns={}),
    )


async def test_docker_host_upgrade_fetches_image_before_stopping_running_container() -> None:
    """DockerModuleHost.upgrade leaves the running container untouched if image pull fails."""
    calls: list[tuple[str, str]] = []
    fail_pull = True

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path.startswith("/networks/"):
            return httpx.Response(200, json={})
        if request.url.path.startswith("/images/") and request.method == "GET":
            return httpx.Response(404, json={"message": "not found"})
        if request.url.path == "/images/create":
            if fail_pull:
                return httpx.Response(200, text='{"error":"registry unavailable"}\n')
            return httpx.Response(200, text='{"status":"Pull complete"}\n')
        if request.url.path.endswith("/stop"):
            return httpx.Response(204)
        if request.method == "DELETE" and request.url.path.startswith("/containers/"):
            return httpx.Response(204)
        if request.url.path == "/containers/create":
            return httpx.Response(201, json={"Id": "cid1234567890"})
        if request.url.path.endswith("/start"):
            return httpx.Response(204)
        return httpx.Response(500, text=f"unexpected {request.method} {request.url.path}")

    transport = httpx.MockTransport(_handler)
    host = DockerModuleHost()
    host._client = lambda timeout_s=60.0: httpx.AsyncClient(  # type: ignore[method-assign]
        transport=transport,
        base_url="http://docker",
        timeout=timeout_s,
    )
    manifest = _sample_manifest("demo")

    # 1. Failed image pull MUST NOT stop or delete the existing container
    with pytest.raises(RuntimeError, match="registry unavailable"):
        await host.upgrade("demo", manifest, {}, env={"ZOS_MODULE_SECRET": "sec"})

    assert not any(path.endswith("/stop") or method == "DELETE" for method, path in calls)

    # 2. Successful upgrade pulls image FIRST, then stops/deletes old container, then creates+starts new
    calls.clear()
    fail_pull = False
    installed = await host.upgrade("demo", manifest, {}, env={"ZOS_MODULE_SECRET": "sec"})
    assert installed.host == "docker"

    paths = [(m, p) for m, p in calls]
    pull_idx = next(i for i, (_, p) in enumerate(paths) if p == "/images/create")
    stop_idx = next(i for i, (_, p) in enumerate(paths) if p.endswith("/stop"))
    del_idx = next(i for i, (m, p) in enumerate(paths) if m == "DELETE" and p.startswith("/containers/"))
    create_idx = next(i for i, (_, p) in enumerate(paths) if p == "/containers/create")
    start_idx = next(i for i, (_, p) in enumerate(paths) if p.endswith("/start"))
    assert pull_idx < stop_idx < del_idx < create_idx < start_idx


async def test_upgrading_disabled_module_preserves_disabled_state_and_logs_retry_failure(
    db_pool: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Upgrading a disabled module keeps its container stopped and stays unregistered in UpstreamManager."""
    db_url = get_test_database_url()
    await init_principal_and_space(db_pool, principal_slug="owner")

    modules_dir = tmp_path / "modules"
    modules_dir.mkdir(parents=True, exist_ok=True)
    (modules_dir / "demo.toml").write_text(
        f"""
manifest_version = 2
slug = "demo"
name = "Demo"
version = "0.1.0"
description = "Demo"

[runtime]
kind = "container"
image = "ghcr.io/example/demo@sha256:{DIGEST}"
mcp_port = 8081
mcp_path = "/mcp"

[storage]
postgres = false

[network]
egress = false

[tiers]
default = "read"
""",
        encoding="utf-8",
    )

    class _StubHost:
        kind = "docker"

        def __init__(self) -> None:
            self.stopped: list[str] = []

        async def install(self, manifest: ModuleManifest, config: dict[str, str], *, env: dict[str, str]) -> InstalledModule:
            return InstalledModule(
                mcp_url="http://127.0.0.1:1/mcp",
                ui_url=None,
                image_pin=manifest.runtime.image or "local",
                host="docker",
            )

        async def uninstall(self, slug: str, *, purge: bool = False) -> None:
            return None

        async def stop(self, slug: str) -> None:
            self.stopped.append(slug)

        async def start(self, slug: str) -> None:
            return None

        async def status(self, slug: str) -> ModuleRuntimeStatus:
            return ModuleRuntimeStatus(host="docker", state="stopped")

        async def upgrade(self, slug: str, manifest: ModuleManifest, config: dict[str, str], *, env: dict[str, str]) -> InstalledModule:
            return await self.install(manifest, config, env=env)

    cfg = Settings(
        database_url=db_url,
        zos_secret_key=generate_secret_key(),
        modules_catalog_dir=modules_dir,
    )
    registry = ProviderRegistry()
    sessions = SessionTracker()
    upstream_mgr = UpstreamManager(db_pool, cfg, registry, sessions, connect_timeout_s=0.2)
    stub_host = _StubHost()
    mgr = ModuleManager(
        db_pool,
        cfg,
        host=stub_host,  # type: ignore[arg-type]
        upstream_manager=upstream_mgr,
        modules_dir=modules_dir,
    )

    await mgr.install("demo", wait_ready=False)
    assert upstream_mgr.get_provider("demo") is not None

    # Exhausted _connect_with_retry logs a warning instead of failing silently
    with caplog.at_level(logging.WARNING, logger="zos.modules.manager"):
        await mgr._connect_with_retry("demo", attempts=1, delay_s=0.01)
    assert any("did not become reachable" in r.message for r in caplog.records)

    # Disable module, then upgrade -> stays disabled & unregistered, container stopped again
    await mgr.disable("demo")
    assert upstream_mgr.get_provider("demo") is None
    stops_before = len(stub_host.stopped)

    upgraded = await mgr.upgrade("demo", wait_ready=False)
    assert upgraded["status"] == "disabled"
    assert upgraded["disabled_at"] is not None
    assert len(stub_host.stopped) == stops_before + 1
    assert upstream_mgr.get_provider("demo") is None

    await upstream_mgr.aclose()


async def test_approval_expiry_during_request_and_wait_returns_expired_error_and_purges_args(
    db_pool: Any,
) -> None:
    """When an approval expires during request_and_wait, return an expiry message and purge args."""
    init = await init_principal_and_space(db_pool, principal_slug="owner")
    client = await AdminService(db_pool).register_bearer_client(name="exp-client")
    ctx = CallContext(
        principal_id=init["principal"]["id"],
        principal_slug="owner",
        space_id=init["space"]["id"],
        space_slug="main",
        client_id=client["client"]["id"],
        client_name="exp-client",
        client_kind="bearer",
        token_id=client["token_id"],
        trust_ceiling="owner",
        scopes=("mcp",),
    )

    mgr = ApprovalManager(
        db_pool,
        secret_key=generate_secret_key(),
        base_url="https://zos.example.com",
        wait_seconds=2.5,
        ttl_seconds=1,
    )
    ok, msg = await mgr.request_and_wait(ctx, "gmail_send", {"to": "alice@example.com"})
    assert ok is False
    assert msg is not None
    assert "expired" in msg.lower()
    assert "/admin/approvals/" not in msg

    async with db_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT status, args_ciphertext, args_nonce FROM pending_approvals WHERE tool = 'gmail_send'"
        )
        row = await cur.fetchone()
    assert row is not None
    assert row["status"] == "expired"
    assert row["args_ciphertext"] is None
    assert row["args_nonce"] is None


async def test_mcp_upstream_logs_warning_when_callbacks_fail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Failing on_tools_updated callback logs a warning instead of being silently suppressed."""
    sessions = SessionTracker()

    async def _boom_tiers(_tools: list[Any]) -> None:
        raise RuntimeError("tier DB error")

    class _FakeToolsResult:
        def __init__(self) -> None:
            self.tools: list[Any] = []

    class _FakeSession:
        async def list_tools(self) -> _FakeToolsResult:
            return _FakeToolsResult()

    provider = McpUpstreamProvider(
        namespace="noisy",
        url="http://127.0.0.1:1/mcp",
        token_source=None,
        sessions=sessions,
        on_tools_updated=_boom_tiers,
    )
    provider._session = _FakeSession()  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING, logger="zos.providers.mcp_upstream"):
        await provider._refresh_tools_and_broadcast()

    assert any("Failed applying manifest tiers for 'noisy'" in r.message for r in caplog.records)
