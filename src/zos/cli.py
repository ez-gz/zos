"""ZOS command-line interface (`zos`).

Delegates all administrative mutations to the shared `AdminService` layer
so CLI and `/admin` share identical behavior and audit events.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import sys
from pathlib import Path
from typing import Annotated

import httpx
import typer
from argon2 import PasswordHasher

from zos.admin_service import AdminService
from zos.catalog import load_catalog, load_module_catalog
from zos.config import Settings
from zos.db import open_pool, run_migrations
from zos.db.queries import init_principal_and_space
from zos.envfile import read_env_file, update_env_file
from zos.importers import IMPORTERS, dumps_jsonl
from zos.modules import ModuleManager
from zos.recovery_kit import encode_recovery_kit
from zos.sync import notify_change

app = typer.Typer(name="zos", help="ZOS MCP router administration CLI.", no_args_is_help=True)
client_app = typer.Typer(help="Manage MCP clients.")
token_app = typer.Typer(help="Manage bearer and OAuth tokens.")
policy_app = typer.Typer(help="Manage per-client and default tool policies.")
actuator_app = typer.Typer(help="Manage dial-in devices (alias for `zos device`).")
device_app = typer.Typer(help="Manage dial-in devices (local MCP servers).")
provider_app = typer.Typer(help="Manage upstream providers.")
upstream_app = typer.Typer(help="Manage routed remote MCP servers.")
catalog_app = typer.Typer(help="Browse and install connectors from the built-in catalog.")
module_app = typer.Typer(help="Manage installable ZOS container modules.")
memory_app = typer.Typer(help="Export host agent memories for the memory module.")
backup_app = typer.Typer(help="Record encrypted backup status.")
owner_app = typer.Typer(help="Manage owner principal settings.")
recovery_kit_app = typer.Typer(help="Inspect the ZOS recovery kit (TTY-only).")

app.add_typer(client_app, name="client")
app.add_typer(token_app, name="token")
app.add_typer(policy_app, name="policy")
app.add_typer(actuator_app, name="actuator")
app.add_typer(device_app, name="device")
app.add_typer(provider_app, name="provider")
app.add_typer(upstream_app, name="upstream")
app.add_typer(catalog_app, name="catalog")
app.add_typer(module_app, name="module")
app.add_typer(memory_app, name="memory")
app.add_typer(backup_app, name="backup")
app.add_typer(owner_app, name="owner")
app.add_typer(recovery_kit_app, name="recovery-kit")


def _settings() -> Settings:
    return Settings.from_env()


def _is_interactive_tty() -> bool:
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


def _prompt_hidden(prompt: str) -> str:
    return getpass.getpass(prompt)


@app.command("migrate")
def migrate_cmd() -> None:
    """Apply pending SQL migrations."""

    async def _run() -> list[str]:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await run_migrations(pool, s.migrations_dir)

    applied = asyncio.run(_run())
    if applied:
        typer.echo(f"Applied migrations: {', '.join(applied)}")
    else:
        typer.echo("Database is up to date.")


@app.command("init")
def init_cmd(
    principal: Annotated[str, typer.Option("--principal", help="Principal slug")] = "owner",
    display_name: Annotated[
        str | None,
        typer.Option(
            "--display-name",
            help="Principal display name (defaults to 'Owner' on first init; preserves existing name when omitted)",
        ),
    ] = None,
    space: Annotated[str, typer.Option("--space", help="Default space slug")] = "main",
    space_name: Annotated[str, typer.Option("--space-name", help="Default space name")] = "Main",
) -> None:
    """Initialize principal, single space, and built-in tool tier seeds."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            await run_migrations(pool, s.migrations_dir)
            res = await init_principal_and_space(
                pool,
                principal_slug=principal,
                display_name=display_name,
                space_slug=space,
                space_name=space_name,
            )
            if display_name is not None:
                await notify_change(pool, kind="owner", slug="", action="rename")
            return res

    res = asyncio.run(_run())
    typer.echo(
        f"Initialized principal={res['principal']['slug']} "
        f"space={res['space']['slug']} "
        f"tiers={res['tier_seed_count']}"
    )


@owner_app.command("show")
def owner_show_cmd(
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Print the owner principal's current display name."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).get_owner(principal_slug=principal)

    try:
        owner = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(str(owner.get("display_name") or ""))


@owner_app.command("rename")
def owner_rename_cmd(
    name: Annotated[str, typer.Argument(help="New owner display name shown in MCP instructions")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Update the owner display name and refresh live MCP server instructions."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            res = await AdminService(pool).rename_owner(
                display_name=name,
                principal_slug=principal,
            )
            await notify_change(pool, kind="owner", slug="", action="rename")
            return res

    try:
        res = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Updated owner display_name={res['display_name']} principal={res['slug']}")


@owner_app.command("set-passphrase")
def owner_set_passphrase_cmd(
    env_file: Annotated[
        Path,
        typer.Option(
            "--env-file",
            help="Path to the ZOS .env file to update (default: .env)",
        ),
    ] = Path(".env"),
) -> None:
    """Interactively set or reset the owner passphrase in .env (TTY-only, never takes argv)."""
    if not _is_interactive_tty():
        typer.echo(
            "Error: `zos owner set-passphrase` requires an interactive terminal (TTY). "
            "Run it directly over SSH as a human.",
            err=True,
        )
        raise typer.Exit(code=2)

    if not env_file.is_file():
        typer.echo(
            f"Error: env file not found: {env_file} (pass --env-file /opt/zos/.env)",
            err=True,
        )
        raise typer.Exit(code=2)

    pass1 = _prompt_hidden("New owner passphrase: ")
    if not pass1:
        typer.echo("Error: passphrase cannot be empty.", err=True)
        raise typer.Exit(code=2)
    pass2 = _prompt_hidden("Confirm new owner passphrase: ")
    if pass1 != pass2:
        typer.echo("Error: passphrases did not match.", err=True)
        raise typer.Exit(code=2)

    pw_hash = PasswordHasher().hash(pass1)
    update_env_file(env_file, {"ZOS_OWNER_PASSWORD_HASH": (pw_hash, True)})
    typer.echo(
        f"Updated ZOS_OWNER_PASSWORD_HASH in {env_file} (chmod 0600). "
        "Recreate ZOS to apply and invalidate existing /admin sessions:\n"
        f"  docker compose --env-file {env_file} -f deploy/docker-compose.yml up -d --force-recreate zos"
    )


@client_app.command("add")
def client_add_cmd(
    name: Annotated[str, typer.Argument(help="Client name")],
    bearer: Annotated[bool, typer.Option("--bearer", help="Create a bearer-token client")] = False,
    trust_ceiling: Annotated[str, typer.Option("--trust-ceiling", help="owner or untrusted")] = "owner",
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Register a new bearer client and print its token once."""
    if not bearer:
        typer.echo("Error: pass --bearer to register a bearer client (OAuth clients register via DCR).", err=True)
        raise typer.Exit(code=2)
    if trust_ceiling not in ("owner", "untrusted"):
        typer.echo("Error: --trust-ceiling must be 'owner' or 'untrusted'.", err=True)
        raise typer.Exit(code=2)

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).register_bearer_client(
                name=name,
                trust_ceiling=trust_ceiling,
                principal_slug=principal,
            )

    res = asyncio.run(_run())
    typer.echo(f"client_id={res['client']['id']}")
    typer.echo(f"token_id={res['token_id']}")
    typer.echo(f"token={res['token']}")


@client_app.command("rename")
def client_rename_cmd(
    client: Annotated[str, typer.Argument(help="Client UUID, oauth_client_id, or name")],
    display_name: Annotated[
        str,
        typer.Argument(help="Owner display name shown in /admin (pass empty string to clear)"),
    ],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Set or clear a client's owner display name."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).rename_client(
                client_identifier=client,
                display_name=display_name,
                principal_slug=principal,
            )

    try:
        res = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(
        f"Renamed client id={res['id']} display_name={res['display_name'] or '(cleared)'} registered={res['name']}"
    )


@client_app.command("delete")
def client_delete_cmd(
    client: Annotated[str, typer.Argument(help="OAuth client UUID, oauth_client_id, or name")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Delete an OAuth client (revokes tokens/codes/policies, preserves audit events)."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).delete_oauth_client(
                client_identifier=client,
                principal_slug=principal,
            )

    res = asyncio.run(_run())
    typer.echo(f"Deleted OAuth client name={res['name']} id={res['id']}")


@client_app.command("disable")
def client_disable_cmd(
    client: Annotated[str, typer.Argument(help="Client UUID, oauth_client_id, or name")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Soft-disable any client and revoke its tokens while preserving audit history and memory authorship."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).disable_client(
                client_identifier=client,
                principal_slug=principal,
            )

    res = asyncio.run(_run())
    typer.echo(
        f"Disabled client name={res['name']} id={res['id']} revoked_tokens={res['revoked_tokens']}"
    )


@token_app.command("create")
def token_create_cmd(
    client_name: Annotated[str, typer.Argument(help="Existing bearer client name")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Mint an additional bearer token for an existing bearer client."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).create_bearer_token(
                client_name=client_name,
                principal_slug=principal,
            )

    res = asyncio.run(_run())
    typer.echo(f"token_id={res['token_id']}")
    typer.echo(f"token={res['token']}")


@token_app.command("revoke")
def token_revoke_cmd(
    target: Annotated[str | None, typer.Argument(help="Token UUID or raw token string")] = None,
    client: Annotated[str | None, typer.Option("--client", help="Revoke all tokens for client name/id")] = None,
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Revoke a token by UUID/raw value or revoke all tokens for a client."""
    if not target and not client:
        typer.echo("Error: pass a token ID/value or --client NAME.", err=True)
        raise typer.Exit(code=2)

    async def _run() -> int:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).revoke_tokens(
                target=target,
                client_identifier=client,
                principal_slug=principal,
            )

    count = asyncio.run(_run())
    typer.echo(f"Revoked {count} token(s).")


@policy_app.command("set")
def policy_set_cmd(
    pattern: Annotated[str, typer.Argument(help="Tool name or pattern (e.g. gmail_send or mac_*)")],
    decision: Annotated[str, typer.Argument(help="allow | deny | require_approval")],
    client: Annotated[str | None, typer.Option("--client", help="Client name or ID (omit for all clients)")] = None,
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Set a policy decision for a tool pattern globally or for a specific client."""
    if decision not in ("allow", "deny", "require_approval"):
        typer.echo("Error: DECISION must be one of: allow, deny, require_approval.", err=True)
        raise typer.Exit(code=2)

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).set_policy(
                pattern=pattern,
                decision=decision,
                client_identifier=client,
                principal_slug=principal,
            )

    row = asyncio.run(_run())
    scope_label = client or "*"
    typer.echo(f"Policy set: client={scope_label} pattern={row['tool_pattern']} decision={row['decision']}")


@policy_app.command("clear")
def policy_clear_cmd(
    pattern: Annotated[str, typer.Argument(help="Tool name or pattern to clear override for")],
    client: Annotated[str | None, typer.Option("--client", help="Client name or ID (omit for all clients)")] = None,
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Clear a policy override so resolution falls back to global/tier default."""

    async def _run() -> bool:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).clear_policy(
                pattern=pattern,
                client_identifier=client,
                principal_slug=principal,
            )

    deleted = asyncio.run(_run())
    scope_label = client or "*"
    if deleted:
        typer.echo(f"Policy cleared: client={scope_label} pattern={pattern}")
    else:
        typer.echo(f"No policy override found: client={scope_label} pattern={pattern}")


@actuator_app.command("add")
@device_app.command("add")
def actuator_add_cmd(
    slug: Annotated[str, typer.Argument(help="Device slug (e.g. mac, studio-mac)")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Register a dial-in device and print its token once."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            res = await AdminService(pool).add_device(
                slug=slug,
                principal_slug=principal,
            )
            await notify_change(pool, kind="device", slug=res["provider"]["slug"], action="add")
            return res

    try:
        res = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"provider_id={res['provider']['id']}")
    typer.echo(f"token_id={res['token_id']}")
    typer.echo(f"token={res['token']}")


@device_app.command("list")
def device_list_cmd(
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """List registered dial-in devices."""

    async def _run() -> list[dict]:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).list_devices(principal_slug=principal)

    items = asyncio.run(_run())
    if not items:
        typer.echo("No devices registered.")
        return
    for d in items:
        state = "enabled" if d["enabled"] else "disabled"
        last_seen = d["last_seen_at"].isoformat() if d.get("last_seen_at") else "never"
        typer.echo(f"{d['slug']}\tstate={state}\tlast_seen={last_seen}")


@device_app.command("rotate")
def device_rotate_cmd(
    slug: Annotated[str, typer.Argument(help="Device slug")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Revoke prior tokens for a device and print a fresh token once."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            res = await AdminService(pool).rotate_device_token(
                slug=slug,
                principal_slug=principal,
            )
            await notify_change(pool, kind="device", slug=slug, action="rotate")
            return res

    try:
        res = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"revoked_tokens={res['revoked_tokens']}")
    typer.echo(f"token_id={res['token_id']}")
    typer.echo(f"token={res['token']}")


@device_app.command("disable")
def device_disable_cmd(
    slug: Annotated[str, typer.Argument(help="Device slug")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Disable a device (hides tools, keeps row)."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            row = await AdminService(pool).disable_device(slug=slug, principal_slug=principal)
            await notify_change(pool, kind="device", slug=row["slug"], action="disable")
            return row

    try:
        row = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Disabled device slug={row['slug']}")


@device_app.command("enable")
def device_enable_cmd(
    slug: Annotated[str, typer.Argument(help="Device slug")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Re-enable a disabled device."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            row = await AdminService(pool).enable_device(slug=slug, principal_slug=principal)
            await notify_change(pool, kind="device", slug=row["slug"], action="enable")
            return row

    try:
        row = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Enabled device slug={row['slug']}")


@device_app.command("remove")
def device_remove_cmd(
    slug: Annotated[str, typer.Argument(help="Device slug")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Remove a device and revoke its tokens."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            res = await AdminService(pool).remove_device(slug=slug, principal_slug=principal)
            await notify_change(pool, kind="device", slug=res["slug"], action="remove")
            return res

    try:
        res = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Removed device slug={res['slug']} revoked_tokens={res['revoked_tokens']}")


@upstream_app.command("add")
def upstream_add_cmd(
    slug: Annotated[str, typer.Argument(help="Unique tool prefix (^[a-z][a-z0-9]{1,15}$, not 'zos')")],
    url: Annotated[str, typer.Option("--url", help="Remote Streamable HTTP MCP server URL")],
    auth: Annotated[str, typer.Option("--auth", help="Auth mode: none | bearer | oauth")] = "none",
    default_tier: Annotated[
        str,
        typer.Option("--default-tier", help="Default tier for tools from this server: read | write | external"),
    ] = "external",
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Register a remote MCP server (`runtime: remote`)."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            row = await AdminService(pool).add_remote_upstream(
                slug=slug,
                url=url,
                auth_mode=auth,
                default_tier=default_tier,
                principal_slug=principal,
            )
            await notify_change(pool, kind="provider", slug=row["slug"], action="add")
            return row

    try:
        row = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    cfg = row["config"]
    typer.echo(
        f"Added upstream slug={row['slug']} url={cfg['url']} "
        f"auth={cfg['auth_mode']} default_tier={cfg['default_tier']}"
    )


@upstream_app.command("set-token")
def upstream_set_token_cmd(
    slug: Annotated[str, typer.Argument(help="Remote MCP upstream slug (auth_mode=bearer)")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Read a bearer token/PAT strictly from stdin and store it encrypted in the vault."""
    if sys.stdin.isatty():
        token = getpass.getpass(f"Bearer token for '{slug}': ").strip()
    else:
        token = sys.stdin.read().strip()
    if not token:
        typer.echo("Error: empty token provided on stdin.", err=True)
        raise typer.Exit(code=2)

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            res = await AdminService(pool).set_upstream_bearer_token(
                slug=slug,
                token=token,
                secret_key=s.zos_secret_key,
                principal_slug=principal,
            )
            await notify_change(pool, kind="provider", slug=res["slug"], action="set_token")
            return res

    try:
        res = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Stored encrypted bearer token for slug={res['slug']}")


@upstream_app.command("connect")
def upstream_connect_cmd(
    slug: Annotated[str, typer.Argument(help="Remote MCP upstream slug (auth_mode=oauth)")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Print the owner-gated browser /connect/<slug> URL for an OAuth remote MCP server."""

    async def _run() -> tuple[str, dict | None]:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            items = await AdminService(pool).list_remote_upstreams(principal_slug=principal)
        match = next((i for i in items if i["slug"] == slug.strip().lower()), None)
        return s.zos_base_url.rstrip("/"), match

    base_url, match = asyncio.run(_run())
    if match is None:
        typer.echo(f"Error: remote MCP upstream not found: {slug}", err=True)
        raise typer.Exit(code=2)
    if match["auth_mode"] != "oauth":
        typer.echo(
            f"Error: upstream '{match['slug']}' uses auth_mode='{match['auth_mode']}', not 'oauth'.",
            err=True,
        )
        raise typer.Exit(code=2)
    typer.echo(f"{base_url}/connect/{match['slug']}")


@upstream_app.command("list")
def upstream_list_cmd(
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """List registered remote MCP servers with status and tool count."""

    async def _run() -> list[dict]:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            items = await AdminService(pool).list_remote_upstreams(principal_slug=principal)
        # Best-effort merge of live status & tool_count from local running ZOS /healthz
        live_by_ns: dict[str, dict] = {}
        for probe_url in ("http://127.0.0.1:8080/healthz", f"{s.zos_base_url.rstrip('/')}/healthz"):
            try:
                async with httpx.AsyncClient(timeout=1.5) as c:
                    r = await c.get(probe_url)
                    if r.status_code == 200:
                        for p in r.json().get("providers", []):
                            live_by_ns[str(p["namespace"])] = p
                        break
            except Exception:
                continue
        for item in items:
            lp = live_by_ns.get(item["slug"])
            if lp is not None:
                item["status"] = lp.get("status", "online" if lp.get("online") else item["status"])
                item["tool_count"] = int(lp.get("tool_count", item["tool_count"]))
        return items

    items = asyncio.run(_run())
    if not items:
        typer.echo("No remote MCP servers registered.")
        return
    for u in items:
        typer.echo(
            f"{u['slug']}\tstatus={u['status']}\ttools={u['tool_count']}\t"
            f"auth={u['auth_mode']}\ttier={u['default_tier']}\turl={u['url']}"
        )


@upstream_app.command("remove")
def upstream_remove_cmd(
    slug: Annotated[str, typer.Argument(help="Remote MCP upstream slug to remove")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Remove a remote MCP server, its vault credential, and its default tier."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            res = await AdminService(pool).remove_remote_upstream(
                slug=slug,
                principal_slug=principal,
            )
            await notify_change(pool, kind="provider", slug=res["slug"], action="remove")
            return res

    try:
        res = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Removed upstream slug={res['slug']}")


@catalog_app.command("list")
def catalog_list_cmd() -> None:
    """List available connectors from the built-in catalog (`catalog/connectors/*.toml`)."""
    entries = load_catalog()
    if not entries:
        typer.echo("No catalog connectors found.")
        return
    for c in entries:
        reg_note = " (pre-reg)" if c.auth.requires_client_registration else ""
        typer.echo(f"{c.slug}\t{c.name}\tauth={c.auth.mode}{reg_note}\turl={c.runtime.url}")


@catalog_app.command("install")
def catalog_install_cmd(
    slug: Annotated[str, typer.Argument(help="Catalog connector slug (e.g. linear, github, cfdocs)")],
    as_slug: Annotated[
        str | None,
        typer.Option("--as", help="Install under a custom prefix/slug (e.g. a second account)"),
    ] = None,
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Install a connector from the catalog and apply its manifest tier rules."""

    async def _run() -> tuple[str, dict]:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            res = await AdminService(pool).install_catalog_connector(
                catalog_slug=slug,
                as_slug=as_slug,
                catalog_dir=s.catalog_dir,
                principal_slug=principal,
            )
            await notify_change(pool, kind="provider", slug=res["provider"]["slug"], action="install")
        return s.zos_base_url.rstrip("/"), res

    try:
        base_url, res = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    manifest = res["manifest"]
    target = res["provider"]["slug"]
    typer.echo(
        f"Installed catalog connector '{manifest.slug}' as slug={target} "
        f"(auth={manifest.auth.mode}, default_tier={manifest.tiers.default})"
    )
    if manifest.auth.mode == "oauth":
        if manifest.auth.requires_client_registration:
            typer.echo(f"Next: set OAuth client credentials in {base_url}/admin/upstreams, then open {base_url}/connect/{target}")
        else:
            typer.echo(f"Next: open {base_url}/connect/{target}")
    elif manifest.auth.mode == "bearer":
        typer.echo(f"Next: run `zos upstream set-token {target}` (stdin) or paste token in {base_url}/admin/upstreams")


@module_app.command("list")
def module_list_cmd(
    catalog: Annotated[bool, typer.Option("--catalog", help="Show available catalog modules")] = False,
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """List installed modules (or available catalog modules with --catalog)."""
    s = _settings()
    if catalog:
        entries = load_module_catalog(s.modules_catalog_dir)
        if not entries:
            typer.echo("No catalog modules found.")
            return
        for m in entries:
            src = m.runtime.image or m.runtime.build or "-"
            typer.echo(
                f"{m.slug}\t{m.name}\tv{m.version}\tpostgres={m.storage.postgres}\t"
                f"egress={m.network.egress}\tsource={src}"
            )
        return

    async def _run() -> list[dict]:
        async with open_pool(s.database_url) as pool:
            return await ModuleManager(pool, s).list_modules(principal_slug=principal)

    items = asyncio.run(_run())
    if not items:
        typer.echo("No modules installed.")
        return
    for item in items:
        typer.echo(
            f"{item['slug']}\tstatus={item['status']}\tv{item['version']}\t"
            f"host={item['host']}\tmcp_url={item['mcp_url'] or '-'}\tui_url={item['ui_url'] or '-'}"
        )


@module_app.command("install")
def module_install_cmd(
    slug: Annotated[str, typer.Argument(help="Catalog module slug (e.g. inbox)")],
    config: Annotated[
        list[str] | None,
        typer.Option("--config", "-c", help="Module config as KEY=VALUE (repeatable)"),
    ] = None,
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Install a module from the catalog."""
    parsed_cfg: dict[str, str] = {}
    for pair in config or []:
        if "=" not in pair:
            typer.echo(f"Error: invalid --config {pair!r}; expected KEY=VALUE", err=True)
            raise typer.Exit(code=2)
        k, v = pair.split("=", 1)
        parsed_cfg[k.strip()] = v

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            res = await ModuleManager(pool, s).install(
                slug,
                config_values=parsed_cfg,
                principal_slug=principal,
                wait_ready=False,
            )
            await notify_change(pool, kind="provider", slug=res["module"]["slug"], action="install")
            return res

    try:
        res = asyncio.run(_run())
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    mod = res["module"]
    typer.echo(
        f"Installed module slug={mod['slug']} version={mod['version']} "
        f"host={mod['host']} status={mod['status']}"
    )
    typer.echo("New tools appear in clients after they refresh/reconnect their ZOS connector.")
    if res.get("instructions"):
        typer.echo("")
        typer.echo(res["instructions"])


@module_app.command("upgrade")
def module_upgrade_cmd(
    slug: Annotated[str, typer.Argument(help="Installed module slug to upgrade")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Upgrade an installed module (rebuilds/pulls image while preserving data, secret, and policy overrides)."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            mod = await ModuleManager(pool, s).upgrade(
                slug,
                principal_slug=principal,
                wait_ready=False,
            )
            await notify_change(pool, kind="provider", slug=mod["slug"], action="upgrade")
            return mod

    try:
        mod = asyncio.run(_run())
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    typer.echo(
        f"Upgraded module slug={mod['slug']} version={mod['version']} "
        f"image_pin={mod['image_pin']}"
    )
    typer.echo("New tools appear in clients after they refresh/reconnect their ZOS connector.")


@module_app.command("attach")
def module_attach_cmd(
    slug: Annotated[str, typer.Argument(help="Module slug")],
    url: Annotated[str, typer.Option("--url", help="Module MCP Streamable HTTP URL")],
    ui_url: Annotated[str | None, typer.Option("--ui-url", help="Optional module UI base URL")] = None,
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Attach a manually-run module's MCP (and optional UI) URL."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            mod = await ModuleManager(pool, s).attach(
                slug,
                mcp_url=url,
                ui_url=ui_url,
                principal_slug=principal,
            )
            await notify_change(pool, kind="provider", slug=mod["slug"], action="attach")
            return mod

    try:
        mod = asyncio.run(_run())
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(
        f"Attached module slug={mod['slug']} mcp_url={mod['mcp_url']} ui_url={mod['ui_url'] or '-'}"
    )


@module_app.command("disable")
def module_disable_cmd(
    slug: Annotated[str, typer.Argument(help="Installed module slug")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Stop a module and hide its tools while keeping its data."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            mod = await ModuleManager(pool, s).disable(slug, principal_slug=principal)
            await notify_change(pool, kind="provider", slug=mod["slug"], action="disable")
            return mod

    try:
        mod = asyncio.run(_run())
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Disabled module slug={mod['slug']}")


@module_app.command("enable")
def module_enable_cmd(
    slug: Annotated[str, typer.Argument(help="Disabled module slug")],
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Re-enable a disabled module."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            mod = await ModuleManager(pool, s).enable(
                slug,
                principal_slug=principal,
                wait_ready=False,
            )
            await notify_change(pool, kind="provider", slug=mod["slug"], action="enable")
            return mod

    try:
        mod = asyncio.run(_run())
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Enabled module slug={mod['slug']}")


@module_app.command("uninstall")
def module_uninstall_cmd(
    slug: Annotated[str, typer.Argument(help="Installed module slug")],
    purge: Annotated[
        bool,
        typer.Option("--purge", help="Also drop the module's Postgres schema, role, and vault secrets"),
    ] = False,
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Uninstall a module (keeps its Postgres schema unless --purge is passed)."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            res = await ModuleManager(pool, s).uninstall(
                slug,
                purge=purge,
                principal_slug=principal,
            )
            await notify_change(pool, kind="provider", slug=res["slug"], action="uninstall")
            return res

    try:
        res = asyncio.run(_run())
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Uninstalled module slug={res['slug']} purge={res['purge']}")


@memory_app.command("export")
def memory_export_cmd(
    source: Annotated[str, typer.Argument(help="Importer source: claude-code | codex")],
    root: Annotated[Path | None, typer.Option("--root", help="Override source root directory")] = None,
) -> None:
    """Discover memories from a host agent directory and emit JSONL on stdout (no DB required)."""
    importer = IMPORTERS.get(source.strip().lower())
    if importer is None:
        typer.echo(f"Error: unknown source '{source}' (supported: {', '.join(sorted(IMPORTERS))})", err=True)
        raise typer.Exit(code=2)
    items = importer.discover(root)
    sys.stdout.write(dumps_jsonl(items))


@backup_app.command("record")
def backup_record_cmd(
    filename: Annotated[str, typer.Option("--filename", help="Encrypted backup filename")],
    size_bytes: Annotated[int, typer.Option("--size-bytes", help="Backup size in bytes")],
    completed_at: Annotated[str | None, typer.Option("--completed-at", help="ISO 8601 UTC timestamp")] = None,
    retained: Annotated[int | None, typer.Option("--retained", help="Number of retained backup files")] = None,
    principal: Annotated[str | None, typer.Option("--principal", help="Principal slug")] = None,
) -> None:
    """Record a completed encrypted backup in the audit log for /admin Overview."""

    async def _run() -> dict:
        s = _settings()
        async with open_pool(s.database_url) as pool:
            return await AdminService(pool).record_backup(
                filename=filename,
                size_bytes=size_bytes,
                completed_at=completed_at,
                retained_count=retained,
                principal_slug=principal,
            )

    res = asyncio.run(_run())
    typer.echo(f"Recorded backup filename={res['filename']} size_bytes={res['size_bytes']}")


@app.command("hash-password")
def hash_password_cmd(
    password: Annotated[str, typer.Option("--password", prompt=True, hide_input=True)],
) -> None:
    """Generate an Argon2id hash for ZOS_OWNER_PASSWORD_HASH."""
    typer.echo(PasswordHasher().hash(password))


@recovery_kit_app.command("show")
def recovery_kit_show_cmd(
    env_file: Annotated[
        Path | None,
        typer.Option(
            "--env-file",
            help="Path to the ZOS .env file (defaults to .env if present, else process env)",
        ),
    ] = None,
) -> None:
    """Print the versioned ZOS recovery kit (`zosrk1-...`) on an interactive TTY only."""
    if not _is_interactive_tty():
        typer.echo(
            "Error: `zos recovery-kit show` requires an interactive terminal (TTY) and "
            "refuses to print secrets to pipes or non-interactive sessions.",
            err=True,
        )
        raise typer.Exit(code=2)

    if env_file is not None:
        if not env_file.is_file():
            typer.echo(f"Error: env file not found: {env_file}", err=True)
            raise typer.Exit(code=2)
        env_vals = read_env_file(env_file)
        secret_key = env_vals.get("ZOS_SECRET_KEY", "").strip()
        backup_key = env_vals.get("ZOS_BACKUP_KEY", "").strip()
    else:
        default_env = Path(".env")
        env_vals = read_env_file(default_env) if default_env.is_file() else {}
        secret_key = (env_vals.get("ZOS_SECRET_KEY") or os.environ.get("ZOS_SECRET_KEY", "")).strip()
        backup_key = (env_vals.get("ZOS_BACKUP_KEY") or os.environ.get("ZOS_BACKUP_KEY", "")).strip()

    missing = [
        name
        for name, val in (("ZOS_SECRET_KEY", secret_key), ("ZOS_BACKUP_KEY", backup_key))
        if not val
    ]
    if missing:
        typer.echo(
            f"Error: missing required key(s): {', '.join(missing)}. "
            "Pass --env-file /opt/zos/.env or run inside the ZOS container.",
            err=True,
        )
        raise typer.Exit(code=2)

    try:
        kit = encode_recovery_kit(secret_key=secret_key, backup_key=backup_key)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    typer.echo("ZOS Recovery Kit (save in your password manager; never paste into chat):")
    typer.echo(kit)
