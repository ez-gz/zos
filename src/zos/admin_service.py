"""Shared admin service layer backing both the `zos` CLI and the `/admin` dashboard.

Every mutation goes through this service and writes the exact audit events to `events`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from mcp.shared.auth import OAuthClientInformationFull
from psycopg import AsyncConnection
from psycopg.rows import DictRow
from psycopg_pool import AsyncConnectionPool
from pydantic import AnyUrl

from zos.audit import record_event
from zos.catalog import get_catalog_entry
from zos.db.queries import (
    add_allowed_redirect_host,
    attach_upstream_credential,
    clear_client_policy,
    clear_upstream_credential,
    create_actuator_provider_and_token,
    create_bearer_client,
    create_remote_upstream,
    delete_dcr_rejected_attempt,
    delete_device_provider,
    delete_oauth_client,
    delete_remote_upstream,
    find_client_by_name_or_id,
    get_principal_and_space,
    get_remote_upstream,
    list_allowed_redirect_hosts,
    list_dcr_rejected_attempts,
    list_device_providers,
    list_remote_upstreams,
    mint_bearer_token_for_client,
    remove_allowed_redirect_host,
    revoke_token,
    set_client_policy,
    set_tool_tier,
    unmark_managed_tier_pattern,
    update_owner_display_name,
)
from zos.db.queries import (
    disable_client as db_disable_client,
)
from zos.db.queries import (
    rename_client as db_rename_client,
)
from zos.db.queries import (
    rotate_device_token as db_rotate_device_token,
)
from zos.db.queries import (
    set_device_enabled as db_set_device_enabled,
)
from zos.policy import Decision, Tier, build_tool_annotations, resolve_decision, resolve_tier
from zos.providers.actuator import ActuatorManager
from zos.providers.upstream_manager import (
    ISSUER_MCP_BEARER,
    UpstreamManager,
    VaultOAuthTokenStorage,
    validate_upstream_url,
)
from zos.router import ZOS_STATUS_TOOL_NAME, ProviderRegistry, SessionTracker, format_tool_name
from zos.router.naming import BUILTIN_PROVIDER_SLUGS, validate_device_slug, validate_upstream_slug
from zos.router.routing import default_tier_for
from zos.vault import CredentialStore, CredentialVault


class AdminService:
    """Single source of truth for ZOS owner administration queries and audited mutations."""

    def __init__(self, pool: AsyncConnectionPool[AsyncConnection[DictRow]]) -> None:
        self.pool = pool

    # ── Mutations (shared by CLI and /admin) ──────────────────────────────

    async def get_owner(
        self,
        *,
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        p, _sp = await get_principal_and_space(self.pool, principal_slug)
        return p

    async def rename_owner(
        self,
        *,
        display_name: str,
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        updated = await update_owner_display_name(
            self.pool,
            display_name=display_name,
            principal_slug=principal_slug,
        )
        p, sp = await get_principal_and_space(self.pool, updated["slug"])
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            event_type="owner.renamed",
            payload={
                "slug": p["slug"],
                "display_name": updated["display_name"],
            },
        )
        return updated

    async def register_bearer_client(
        self,
        *,
        name: str,
        trust_ceiling: str = "owner",
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        if trust_ceiling not in ("owner", "untrusted"):
            raise ValueError("trust_ceiling must be 'owner' or 'untrusted'")
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Client name must be non-empty")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        res = await create_bearer_client(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            name=clean_name,
            trust_ceiling=trust_ceiling,
        )
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            client_id=res["client"]["id"],
            event_type="client.registered",
            payload={"name": clean_name, "kind": "bearer", "trust_ceiling": trust_ceiling},
        )
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            client_id=res["client"]["id"],
            event_type="token.issued",
            payload={"token_id": str(res["token_id"]), "kind": "bearer"},
        )
        return res

    async def create_bearer_token(
        self,
        *,
        client_name: str,
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        res = await mint_bearer_token_for_client(
            self.pool,
            principal_id=p["id"],
            client_name=client_name,
        )
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            client_id=res["client"]["id"],
            event_type="token.issued",
            payload={"token_id": str(res["token_id"]), "kind": "bearer"},
        )
        return res

    async def revoke_tokens(
        self,
        *,
        target: str | None = None,
        client_identifier: str | None = None,
        principal_slug: str | None = None,
    ) -> int:
        if not target and not client_identifier:
            raise ValueError("Must specify target token or client_identifier")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        client_id: UUID | None = None
        token_id: UUID | None = None
        raw_token: str | None = None

        if client_identifier:
            c = await find_client_by_name_or_id(
                self.pool, principal_id=p["id"], identifier=client_identifier
            )
            if c is None:
                raise ValueError(f"Client not found: {client_identifier}")
            client_id = c["id"]
        elif target:
            try:
                token_id = UUID(target)
            except ValueError:
                raw_token = target

        count = await revoke_token(
            self.pool,
            token_id=token_id,
            raw_token=raw_token,
            client_id=client_id,
        )
        if count > 0:
            await record_event(
                self.pool,
                principal_id=p["id"],
                space_id=sp["id"],
                client_id=client_id,
                event_type="token.revoked",
                payload={"count": count, "token_id": str(token_id) if token_id else None},
            )
        return count

    async def rename_client(
        self,
        *,
        client_identifier: str,
        display_name: str,
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        """Set (or clear if blank) the owner display name for a client and record client.renamed."""
        clean_id = client_identifier.strip()
        if not clean_id:
            raise ValueError("Must specify client ID or name to rename")

        clean_display = display_name.strip()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean_display):
            raise ValueError("Display name cannot contain control characters")
        if len(clean_display) > 120:
            raise ValueError("Display name must be at most 120 characters")
        new_display_name: str | None = clean_display or None

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        c = await find_client_by_name_or_id(self.pool, principal_id=p["id"], identifier=clean_id)
        if c is None:
            raise ValueError(f"Client not found: {clean_id}")

        old_display_name = c.get("display_name")
        updated = await db_rename_client(
            self.pool,
            principal_id=p["id"],
            client_id=c["id"],
            display_name=new_display_name,
        )
        if updated is None:
            raise ValueError(f"Client not found: {clean_id}")

        updated["effective_name"] = updated["display_name"] or updated["name"]
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            client_id=updated["id"],
            event_type="client.renamed",
            payload={
                "old_display_name": old_display_name,
                "new_display_name": updated["display_name"],
                "registered_name": updated["name"],
                "kind": updated["kind"],
            },
        )
        return updated

    async def delete_oauth_client(
        self,
        *,
        client_identifier: str,
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        clean_id = client_identifier.strip()
        if not clean_id:
            raise ValueError("Must specify OAuth client ID or name to delete")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        c = await find_client_by_name_or_id(self.pool, principal_id=p["id"], identifier=clean_id)
        if c is None:
            raise ValueError(f"Client not found: {clean_id}")
        if c["kind"] != "oauth":
            raise ValueError("Only OAuth clients can be deleted; disable bearer clients instead.")

        deleted = await delete_oauth_client(self.pool, principal_id=p["id"], client_id=c["id"])
        if deleted is None:
            raise ValueError(f"OAuth client not found: {clean_id}")

        deleted["effective_name"] = deleted.get("display_name") or deleted["name"]
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            client_id=None,
            event_type="client.deleted",
            payload={
                "deleted_client_id": str(deleted["id"]),
                "name": deleted["name"],
                "display_name": deleted.get("display_name"),
                "kind": "oauth",
                "oauth_client_id": deleted.get("oauth_client_id"),
                "revoked_tokens": int(deleted.get("revoked_tokens", 0)),
            },
        )
        return deleted

    async def disable_client(
        self,
        *,
        client_identifier: str,
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        """Soft-disable any client (bearer or oauth), revoking tokens while preserving history."""
        clean_id = client_identifier.strip()
        if not clean_id:
            raise ValueError("Must specify client ID or name to disable")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        c = await find_client_by_name_or_id(self.pool, principal_id=p["id"], identifier=clean_id)
        if c is None:
            raise ValueError(f"Active client not found: {clean_id}")

        disabled = await db_disable_client(self.pool, principal_id=p["id"], client_id=c["id"])
        if disabled is None:
            raise ValueError(f"Client already disabled or not found: {clean_id}")

        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            client_id=disabled["id"],
            event_type="client.disabled",
            payload={
                "name": disabled["name"],
                "kind": disabled["kind"],
                "revoked_tokens": disabled["revoked_tokens"],
            },
        )
        return disabled

    async def set_policy(
        self,
        *,
        pattern: str,
        decision: str,
        client_identifier: str | None = None,
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        clean_pattern = pattern.strip()
        if not clean_pattern:
            raise ValueError("Tool pattern must be non-empty")
        if decision not in ("allow", "deny", "require_approval"):
            raise ValueError("decision must be one of: allow, deny, require_approval")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        client_id: UUID | None = None
        scope_label = "*"
        if client_identifier:
            c = await find_client_by_name_or_id(
                self.pool, principal_id=p["id"], identifier=client_identifier
            )
            if c is None:
                raise ValueError(f"Client not found: {client_identifier}")
            client_id = c["id"]
            scope_label = c["name"]

        row = await set_client_policy(
            self.pool,
            principal_id=p["id"],
            client_id=client_id,
            tool_pattern=clean_pattern,
            decision=decision,
        )
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            client_id=client_id,
            event_type="policy.changed",
            tool=clean_pattern,
            decision=decision,
            payload={"action": "set", "client": scope_label},
        )
        return row

    async def clear_policy(
        self,
        *,
        pattern: str,
        client_identifier: str | None = None,
        principal_slug: str | None = None,
    ) -> bool:
        clean_pattern = pattern.strip()
        if not clean_pattern:
            raise ValueError("Tool pattern must be non-empty")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        client_id: UUID | None = None
        scope_label = "*"
        if client_identifier:
            c = await find_client_by_name_or_id(
                self.pool, principal_id=p["id"], identifier=client_identifier
            )
            if c is None:
                raise ValueError(f"Client not found: {client_identifier}")
            client_id = c["id"]
            scope_label = c["name"]

        deleted = await clear_client_policy(
            self.pool,
            principal_id=p["id"],
            client_id=client_id,
            tool_pattern=clean_pattern,
        )
        if deleted:
            await record_event(
                self.pool,
                principal_id=p["id"],
                space_id=sp["id"],
                client_id=client_id,
                event_type="policy.changed",
                tool=clean_pattern,
                decision="cleared",
                payload={"action": "cleared", "client": scope_label},
            )
        return deleted

    async def add_device(
        self,
        *,
        slug: str,
        principal_slug: str | None = None,
        actuator_manager: ActuatorManager | None = None,
    ) -> dict[str, Any]:
        """Register a new local device (dial-in MCP server), mint its token, and audit."""
        clean_slug = validate_device_slug(slug)
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        res = await create_actuator_provider_and_token(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            slug=clean_slug,
        )
        if actuator_manager is not None:
            actuator_manager.enable_device(clean_slug, res["provider"]["id"])
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=res["provider"]["id"],
            event_type="device.added",
            outcome="ok",
            payload={"slug": clean_slug},
        )
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=res["provider"]["id"],
            event_type="token.issued",
            payload={"token_id": str(res["token_id"]), "kind": "actuator", "slug": clean_slug},
        )
        return res

    async def add_actuator(
        self,
        *,
        slug: str,
        principal_slug: str | None = None,
        actuator_manager: ActuatorManager | None = None,
    ) -> dict[str, Any]:
        """Backwards-compatible alias for `add_device`."""
        return await self.add_device(
            slug=slug,
            principal_slug=principal_slug,
            actuator_manager=actuator_manager,
        )

    async def list_devices(
        self,
        *,
        registry: ProviderRegistry | None = None,
        principal_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        """List registered devices merged with live online status and tool count."""
        try:
            p, _sp = await get_principal_and_space(self.pool, principal_slug)
        except ValueError:
            return []
        rows = await list_device_providers(self.pool, principal_id=p["id"])
        out: list[dict[str, Any]] = []
        for row in rows:
            slug = str(row["slug"])
            live = registry.get(slug) if registry is not None else None
            online = bool(live is not None and live.is_online())
            tool_count = int(getattr(live, "tool_count", 0)) if online else 0
            out.append(
                {
                    "id": row["id"],
                    "slug": slug,
                    "enabled": bool(row["enabled"]),
                    "online": online,
                    "tool_count": tool_count,
                    "last_seen_at": row.get("last_seen_at"),
                    "created_at": row.get("created_at"),
                }
            )
        return out

    async def rotate_device_token(
        self,
        *,
        slug: str,
        principal_slug: str | None = None,
        actuator_manager: ActuatorManager | None = None,
    ) -> dict[str, Any]:
        """Revoke existing device tokens, disconnect live WS, mint a fresh token, and audit."""
        clean_slug = validate_device_slug(slug)
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        res = await db_rotate_device_token(self.pool, principal_id=p["id"], slug=clean_slug)
        if actuator_manager is not None:
            await actuator_manager.disconnect_device(clean_slug, reason="Device token rotated")
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=res["provider"]["id"],
            event_type="device.token_rotated",
            outcome="ok",
            payload={
                "slug": clean_slug,
                "token_id": str(res["token_id"]),
                "revoked_tokens": res["revoked_tokens"],
            },
        )
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=res["provider"]["id"],
            event_type="token.issued",
            payload={"token_id": str(res["token_id"]), "kind": "actuator", "slug": clean_slug},
        )
        return res

    async def disable_device(
        self,
        *,
        slug: str,
        principal_slug: str | None = None,
        actuator_manager: ActuatorManager | None = None,
    ) -> dict[str, Any]:
        """Disable a device (hide tools and close live WS while preserving row and tokens)."""
        clean_slug = validate_device_slug(slug)
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        row = await db_set_device_enabled(
            self.pool, principal_id=p["id"], slug=clean_slug, enabled=False
        )
        if actuator_manager is not None:
            await actuator_manager.disable_device(clean_slug)
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=row["id"],
            event_type="device.disabled",
            outcome="ok",
            payload={"slug": clean_slug},
        )
        return row

    async def enable_device(
        self,
        *,
        slug: str,
        principal_slug: str | None = None,
        actuator_manager: ActuatorManager | None = None,
    ) -> dict[str, Any]:
        """Re-enable a disabled device so it can dial back in."""
        clean_slug = validate_device_slug(slug)
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        row = await db_set_device_enabled(
            self.pool, principal_id=p["id"], slug=clean_slug, enabled=True
        )
        if actuator_manager is not None:
            actuator_manager.enable_device(clean_slug, row["id"])
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=row["id"],
            event_type="device.enabled",
            outcome="ok",
            payload={"slug": clean_slug},
        )
        return row

    async def remove_device(
        self,
        *,
        slug: str,
        principal_slug: str | None = None,
        actuator_manager: ActuatorManager | None = None,
    ) -> dict[str, Any]:
        """Disconnect live WS, revoke tokens, remove device row (preserving audit events)."""
        clean_slug = validate_device_slug(slug)
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        if actuator_manager is not None:
            await actuator_manager.remove_device(clean_slug)
        deleted = await delete_device_provider(self.pool, principal_id=p["id"], slug=clean_slug)
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=None,
            event_type="device.removed",
            outcome="ok",
            payload={
                "slug": clean_slug,
                "deleted_provider_id": str(deleted["id"]),
                "revoked_tokens": deleted["revoked_tokens"],
            },
        )
        return deleted

    async def list_allowed_redirect_hosts(self) -> list[dict[str, Any]]:
        return await list_allowed_redirect_hosts(self.pool)

    async def list_dcr_rejected_attempts(self) -> list[dict[str, Any]]:
        return await list_dcr_rejected_attempts(self.pool)

    async def allow_redirect_host(
        self,
        *,
        host: str,
        principal_slug: str | None = None,
    ) -> str:
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        clean = await add_allowed_redirect_host(self.pool, host=host, source="manual")
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            event_type="redirect_host.allowed",
            outcome="ok",
            payload={"host": clean},
        )
        return clean

    async def remove_redirect_host(
        self,
        *,
        host: str,
        principal_slug: str | None = None,
    ) -> bool:
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        clean = host.strip().lower().rstrip(".")
        removed = await remove_allowed_redirect_host(self.pool, host=clean)
        if removed:
            await record_event(
                self.pool,
                principal_id=p["id"],
                space_id=sp["id"],
                event_type="redirect_host.removed",
                outcome="ok",
                payload={"host": clean},
            )
        return removed

    async def dismiss_dcr_rejected_attempt(
        self,
        *,
        attempt_id: int,
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        deleted = await delete_dcr_rejected_attempt(self.pool, attempt_id=attempt_id)
        if deleted is None:
            raise ValueError(f"Blocked attempt {attempt_id} not found")
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            event_type="redirect_host.dismissed",
            outcome="ok",
            payload={"host": deleted["host"], "client_name": deleted["client_name"]},
        )
        return deleted

    async def record_backup(
        self,
        *,
        filename: str,
        size_bytes: int,
        completed_at: str | None = None,
        retained_count: int | None = None,
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        clean_name = filename.strip()
        if not clean_name:
            raise ValueError("filename must be non-empty")
        if size_bytes < 0:
            raise ValueError("size_bytes must be non-negative")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        payload: dict[str, Any] = {
            "filename": clean_name,
            "size_bytes": int(size_bytes),
        }
        if completed_at:
            payload["completed_at"] = completed_at.strip()
        if retained_count is not None:
            payload["retained_count"] = int(retained_count)

        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            event_type="backup.completed",
            outcome="ok",
            payload=payload,
        )
        return payload

    async def set_tool_tier(
        self,
        *,
        pattern: str,
        tier: str,
        principal_slug: str | None = None,
    ) -> dict[str, Any]:
        clean_pattern = pattern.strip()
        clean_tier = tier.strip().lower()
        if not clean_pattern:
            raise ValueError("Tool pattern must be non-empty")
        if clean_tier not in ("read", "write", "external"):
            raise ValueError("tier must be one of: read, write, external")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        row = await set_tool_tier(
            self.pool,
            principal_id=p["id"],
            tool_pattern=clean_pattern,
            tier=clean_tier,
        )
        await unmark_managed_tier_pattern(
            self.pool,
            principal_id=p["id"],
            tool_pattern=clean_pattern,
        )
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            event_type="tier.changed",
            tool=clean_pattern,
            decision=clean_tier,
            outcome="ok",
            payload={"tool_pattern": clean_pattern, "tier": clean_tier},
        )
        return row

    async def add_remote_upstream(
        self,
        *,
        slug: str,
        url: str,
        auth_mode: str,
        default_tier: str = "external",
        extra_config: dict[str, Any] | None = None,
        principal_slug: str | None = None,
        upstream_manager: UpstreamManager | None = None,
    ) -> dict[str, Any]:
        clean_slug = validate_upstream_slug(slug)
        if clean_slug in BUILTIN_PROVIDER_SLUGS:
            raise ValueError(f"Slug '{clean_slug}' is reserved for a built-in provider")
        clean_url = validate_upstream_url(url)
        clean_auth = auth_mode.strip().lower()
        if clean_auth not in ("none", "bearer", "oauth"):
            raise ValueError("auth_mode must be one of: none, bearer, oauth")
        clean_tier = default_tier.strip().lower()
        if clean_tier not in ("read", "write", "external"):
            raise ValueError("default_tier must be one of: read, write, external")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        row = await create_remote_upstream(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            slug=clean_slug,
            url=clean_url,
            auth_mode=clean_auth,
            default_tier=clean_tier,
            extra_config=extra_config,
        )
        if upstream_manager is not None:
            await upstream_manager.hot_register_from_row(row, connect=True)

        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=row["id"],
            event_type="upstream.added",
            outcome="ok",
            payload={
                "slug": clean_slug,
                "url": clean_url,
                "auth_mode": clean_auth,
                "default_tier": clean_tier,
            },
        )
        return row

    async def install_catalog_connector(
        self,
        *,
        catalog_slug: str,
        as_slug: str | None = None,
        catalog_dir: Path | None = None,
        principal_slug: str | None = None,
        upstream_manager: UpstreamManager | None = None,
    ) -> dict[str, Any]:
        manifest = get_catalog_entry(catalog_slug, catalog_dir)
        if manifest is None:
            raise ValueError(f"Catalog connector not found: {catalog_slug}")

        target_slug = validate_upstream_slug(as_slug) if (as_slug and as_slug.strip()) else manifest.slug
        extra_config: dict[str, Any] = {
            "catalog_slug": manifest.slug,
            "manifest_version": manifest.manifest_version,
            "manifest_tiers": {
                "default": manifest.tiers.default,
                "patterns": dict(manifest.tiers.patterns),
            },
            "requires_client_registration": manifest.auth.requires_client_registration,
            "managed_tier_patterns": [],
        }
        if manifest.auth.token_help:
            extra_config["token_help"] = manifest.auth.token_help
        if manifest.auth.client_help:
            extra_config["client_help"] = manifest.auth.client_help

        row = await self.add_remote_upstream(
            slug=target_slug,
            url=manifest.runtime.url,
            auth_mode=manifest.auth.mode,
            default_tier=manifest.tiers.default,
            extra_config=extra_config,
            principal_slug=principal_slug,
            upstream_manager=upstream_manager,
        )
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=row["id"],
            event_type="catalog.installed",
            outcome="ok",
            payload={
                "catalog_slug": manifest.slug,
                "slug": target_slug,
                "auth_mode": manifest.auth.mode,
                "default_tier": manifest.tiers.default,
            },
        )
        return {"manifest": manifest, "provider": row}

    async def set_upstream_oauth_client(
        self,
        *,
        slug: str,
        client_id: str,
        client_secret: str,
        secret_key: str,
        base_url: str,
        principal_slug: str | None = None,
        upstream_manager: UpstreamManager | None = None,
    ) -> dict[str, Any]:
        """Store pre-registered OAuth client_id + client_secret in vault for non-DCR upstreams."""
        clean_slug = slug.strip().lower()
        clean_cid = client_id.strip()
        clean_csec = client_secret.strip()
        if not clean_cid or not clean_csec:
            raise ValueError("Both client_id and client_secret are required")
        if not secret_key:
            raise ValueError("ZOS_SECRET_KEY is not configured; cannot encrypt OAuth client credentials")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        row = await get_remote_upstream(self.pool, slug=clean_slug, principal_id=p["id"])
        if row is None:
            raise ValueError(f"Remote MCP upstream not found: {clean_slug}")
        cfg = row["config"] if isinstance(row.get("config"), dict) else {}
        if str(cfg.get("auth_mode") or "").lower() != "oauth":
            raise ValueError(f"Upstream '{clean_slug}' is not an OAuth upstream")

        store = CredentialStore(self.pool, CredentialVault(secret_key))
        storage = VaultOAuthTokenStorage(
            store=store,
            principal_id=p["id"],
            slug=clean_slug,
            credential_id=row.get("credential_id"),
        )
        callback_url = f"{base_url.rstrip('/')}/connect/{clean_slug}/callback"
        client_info = OAuthClientInformationFull(
            client_id=clean_cid,
            client_secret=clean_csec,
            client_name=f"ZOS ({clean_slug})",
            redirect_uris=[AnyUrl(callback_url)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="client_secret_post",
        )
        await storage.set_client_info(client_info)
        assert storage.credential_id is not None
        await attach_upstream_credential(
            self.pool,
            provider_id=row["id"],
            credential_id=storage.credential_id,
        )
        if upstream_manager is not None:
            refreshed = await get_remote_upstream(self.pool, slug=clean_slug, principal_id=p["id"])
            if refreshed is not None:
                await upstream_manager.hot_register_from_row(refreshed, connect=False)

        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=row["id"],
            event_type="upstream.oauth_client_set",
            outcome="ok",
            payload={"slug": clean_slug, "credential_id": str(storage.credential_id)},
        )
        return {"slug": clean_slug, "credential_id": storage.credential_id}

    async def set_upstream_bearer_token(
        self,
        *,
        slug: str,
        token: str,
        secret_key: str,
        principal_slug: str | None = None,
        upstream_manager: UpstreamManager | None = None,
    ) -> dict[str, Any]:
        clean_slug = slug.strip().lower()
        clean_token = token.strip()
        if not clean_token:
            raise ValueError("Token must be non-empty")
        if not secret_key:
            raise ValueError("ZOS_SECRET_KEY is not configured; cannot encrypt bearer token")

        p, sp = await get_principal_and_space(self.pool, principal_slug)
        row = await get_remote_upstream(self.pool, slug=clean_slug, principal_id=p["id"])
        if row is None:
            raise ValueError(f"Remote MCP upstream not found: {clean_slug}")
        cfg = row["config"] if isinstance(row.get("config"), dict) else {}
        if str(cfg.get("auth_mode") or "").lower() != "bearer":
            raise ValueError(
                f"Upstream '{clean_slug}' uses auth_mode='{cfg.get('auth_mode')}', not 'bearer'"
            )

        store = CredentialStore(self.pool, CredentialVault(secret_key))
        cred_id = await store.save_credential(
            principal_id=p["id"],
            issuer=ISSUER_MCP_BEARER,
            account=clean_slug,
            payload={"access_token": clean_token},
        )
        await attach_upstream_credential(
            self.pool,
            provider_id=row["id"],
            credential_id=cred_id,
        )
        if upstream_manager is not None:
            await upstream_manager.hot_update_bearer_token(clean_slug, cred_id)

        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=row["id"],
            event_type="upstream.token_set",
            outcome="ok",
            payload={"slug": clean_slug, "credential_id": str(cred_id)},
        )
        return {"slug": clean_slug, "provider_id": row["id"], "credential_id": cred_id}

    async def disconnect_remote_upstream(
        self,
        *,
        slug: str,
        principal_slug: str | None = None,
        upstream_manager: UpstreamManager | None = None,
    ) -> dict[str, Any]:
        clean_slug = slug.strip().lower()
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        row = await get_remote_upstream(self.pool, slug=clean_slug, principal_id=p["id"])
        if row is None:
            raise ValueError(f"Remote MCP upstream not found: {clean_slug}")

        old_cred_id = await clear_upstream_credential(self.pool, provider_id=row["id"])
        if old_cred_id is not None:
            async with self.pool.connection() as conn:
                await conn.execute("DELETE FROM credentials WHERE id = %s", (old_cred_id,))
                await conn.commit()

        if upstream_manager is not None:
            await upstream_manager.hot_disconnect(clean_slug)

        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            provider_id=row["id"],
            event_type="upstream.disconnected",
            outcome="ok",
            payload={"slug": clean_slug},
        )
        return {"slug": clean_slug, "provider_id": row["id"]}

    async def remove_remote_upstream(
        self,
        *,
        slug: str,
        principal_slug: str | None = None,
        upstream_manager: UpstreamManager | None = None,
    ) -> dict[str, Any]:
        clean_slug = slug.strip().lower()
        p, sp = await get_principal_and_space(self.pool, principal_slug)
        existing = await get_remote_upstream(self.pool, slug=clean_slug, principal_id=p["id"])
        if existing is not None:
            ecfg = existing.get("config") if isinstance(existing.get("config"), dict) else {}
            if ecfg.get("is_module"):
                raise ValueError(
                    f"'{clean_slug}' is a managed module; uninstall it from /admin/modules or `zos module uninstall {clean_slug}`"
                )
        deleted = await delete_remote_upstream(self.pool, principal_id=p["id"], slug=clean_slug)
        if deleted is None:
            raise ValueError(f"Remote MCP upstream not found: {clean_slug}")

        if upstream_manager is not None:
            await upstream_manager.hot_remove(clean_slug)

        await record_event(
            self.pool,
            principal_id=p["id"],
            space_id=sp["id"],
            event_type="upstream.removed",
            outcome="ok",
            payload={"slug": clean_slug, "deleted_provider_id": str(deleted["id"])},
        )
        return deleted

    async def list_remote_upstreams(
        self,
        *,
        upstream_manager: UpstreamManager | None = None,
        principal_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        p, _sp = await get_principal_and_space(self.pool, principal_slug)
        rows = await list_remote_upstreams(self.pool, principal_id=p["id"])
        items: list[dict[str, Any]] = []
        for row in rows:
            slug = str(row["slug"])
            cfg = row["config"] if isinstance(row.get("config"), dict) else {}
            if cfg.get("is_module"):
                continue
            auth_mode = str(cfg.get("auth_mode") or "none").lower()
            has_cred = row.get("credential_id") is not None
            rt = upstream_manager.get_runtime_info(slug) if upstream_manager is not None else None
            if rt is not None:
                status = rt["status"]
                online = rt["online"]
                tool_count = rt["tool_count"]
                last_error = rt["last_error"]
            else:
                online = False
                tool_count = 0
                last_error = None
                if auth_mode in ("bearer", "oauth") and not has_cred:
                    status = "not_configured"
                else:
                    status = "offline"
            items.append(
                {
                    "id": row["id"],
                    "slug": slug,
                    "url": str(cfg.get("url") or ""),
                    "auth_mode": auth_mode,
                    "default_tier": str(cfg.get("default_tier") or "external"),
                    "catalog_slug": cfg.get("catalog_slug"),
                    "requires_client_registration": bool(cfg.get("requires_client_registration", False)),
                    "token_help": str(cfg.get("token_help") or ""),
                    "client_help": str(cfg.get("client_help") or ""),
                    "has_credential": has_cred,
                    "status": status,
                    "online": online,
                    "tool_count": tool_count,
                    "last_error": last_error,
                    "last_seen_at": row["last_seen_at"],
                }
            )
        return items

    # ── Read Queries (for /admin pages) ───────────────────────────────────

    async def get_overview(
        self,
        registry: ProviderRegistry,
        sessions: SessionTracker,
    ) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT slug, kind, enabled, last_seen_at, config
                FROM providers
                ORDER BY slug ASC
                """
            )
            db_providers = {row["slug"]: dict(row) for row in await cur.fetchall()}

            cur = await conn.execute(
                """
                SELECT created_at, payload
                FROM events
                WHERE type = 'backup.completed' AND outcome = 'ok'
                ORDER BY id DESC
                LIMIT 1
                """
            )
            backup_row = await cur.fetchone()

            cur = await conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM pending_approvals
                WHERE status = 'pending' AND expires_at > now()
                """
            )
            pending_approvals_row = await cur.fetchone()

        providers: list[dict[str, Any]] = []
        seen: set[str] = set()
        for p in registry.all_providers():
            seen.add(p.namespace)
            db_row = db_providers.get(p.namespace)
            providers.append(
                {
                    "namespace": p.namespace,
                    "kind": p.kind,
                    "backend": getattr(p, "backend", None),
                    "online": p.is_online(),
                    "last_seen_at": db_row["last_seen_at"] if db_row else None,
                }
            )
        for slug, db_row in sorted(db_providers.items()):
            if slug in seen:
                continue
            cfg = db_row.get("config") or {}
            providers.append(
                {
                    "namespace": slug,
                    "kind": db_row["kind"],
                    "backend": cfg.get("backend") if isinstance(cfg, dict) else None,
                    "online": False,
                    "last_seen_at": db_row["last_seen_at"],
                }
            )

        last_backup = None
        if backup_row is not None:
            bpay = backup_row["payload"] if isinstance(backup_row["payload"], dict) else {}
            last_backup = {
                "filename": bpay.get("filename"),
                "size_bytes": int(bpay["size_bytes"]) if bpay.get("size_bytes") is not None else None,
                "completed_at": bpay.get("completed_at") or backup_row["created_at"],
                "retained_count": bpay.get("retained_count"),
            }

        return {
            "active_sessions": sessions.count,
            "providers": providers,
            "last_backup": last_backup,
            "pending_approvals_count": int(pending_approvals_row["cnt"]) if pending_approvals_row is not None else 0,
        }

    @staticmethod
    def _extract_redirect_hosts(redirect_uris: list[str] | None) -> list[str]:
        hosts: list[str] = []
        seen: set[str] = set()
        for uri in redirect_uris or ():
            try:
                host = (urlsplit(uri).hostname or "").strip().lower()
            except ValueError:
                host = ""
            if host and host not in seen:
                seen.add(host)
                hosts.append(host)
        return hosts

    @staticmethod
    def _short_client_id(client_id: Any, oauth_client_id: str | None) -> str:
        if oauth_client_id:
            return oauth_client_id[:14]
        return str(client_id)[:8]

    async def list_clients(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        where_clause = "" if include_disabled else "WHERE c.disabled_at IS NULL"
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT
                    c.id,
                    c.name,
                    c.display_name,
                    c.kind,
                    c.oauth_client_id,
                    c.redirect_uris,
                    c.trust_ceiling,
                    c.created_at,
                    c.last_seen_at,
                    c.disabled_at,
                    COUNT(t.id) FILTER (
                        WHERE t.revoked_at IS NULL
                          AND (t.expires_at IS NULL OR t.expires_at > now())
                          AND t.kind IN ('bearer', 'access', 'refresh')
                    ) AS active_token_count
                FROM clients c
                LEFT JOIN tokens t ON t.client_id = c.id
                {where_clause}
                GROUP BY c.id
                ORDER BY c.created_at DESC
                """
            )
            results: list[dict[str, Any]] = []
            for raw in await cur.fetchall():
                item = dict(raw)
                display_name = (item.get("display_name") or "").strip() or None
                item["display_name"] = display_name
                item["effective_name"] = display_name or item["name"]
                item["short_id"] = self._short_client_id(item["id"], item.get("oauth_client_id"))
                item["redirect_hosts"] = self._extract_redirect_hosts(item.get("redirect_uris"))
                results.append(item)
            return results

    async def get_policy_matrix(self, registry: ProviderRegistry) -> dict[str, Any]:
        clients = await self.list_clients()
        try:
            p, _ = await get_principal_and_space(self.pool)
            principal_id: UUID | None = p["id"]
        except ValueError:
            principal_id = None

        tiers: dict[str, Tier] = {}
        global_rules: dict[str, Decision] = {}
        client_rules_by_id: dict[UUID, dict[str, Decision]] = {}

        if principal_id is not None:
            async with self.pool.connection() as conn:
                cur = await conn.execute(
                    "SELECT tool_pattern, tier FROM tool_tiers WHERE principal_id = %s",
                    (principal_id,),
                )
                tiers = {row["tool_pattern"]: row["tier"] for row in await cur.fetchall()}

                cur = await conn.execute(
                    "SELECT client_id, tool_pattern, decision FROM client_policies WHERE principal_id = %s",
                    (principal_id,),
                )
                for row in await cur.fetchall():
                    cid = row["client_id"]
                    if cid is None:
                        global_rules[row["tool_pattern"]] = row["decision"]
                    else:
                        client_rules_by_id.setdefault(cid, {})[row["tool_pattern"]] = row["decision"]

        # Build merged tool catalog from online providers + zos_status + known tier seeds
        merged_tools: list[dict[str, Any]] = []
        seen_names: set[str] = set()

        def _add_tool(
            exposed_name: str,
            provider_slug: str,
            online: bool,
            destructive_hint: bool | None = None,
            idempotent_hint: bool | None = None,
            default_tier: Tier = "external",
        ) -> None:
            if exposed_name in seen_names:
                return
            seen_names.add(exposed_name)
            tier = resolve_tier(exposed_name, tiers, default_tier=default_tier)
            ann = build_tool_annotations(
                tier,
                destructive_hint=destructive_hint,
                idempotent_hint=idempotent_hint,
            )
            global_override = global_rules.get(exposed_name)
            per_client: list[dict[str, Any]] = []
            for c in clients:
                c_rules = client_rules_by_id.get(c["id"], {})
                eff = resolve_decision(
                    exposed_name,
                    tier=tier,
                    trust_ceiling=c["trust_ceiling"],
                    client_rules=c_rules,
                    global_rules=global_rules,
                )
                per_client.append(
                    {
                        "client_id": c["id"],
                        "client_name": c["effective_name"],
                        "effective": eff,
                        "explicit": c_rules.get(exposed_name),
                    }
                )
            merged_tools.append(
                {
                    "name": exposed_name,
                    "provider": provider_slug,
                    "online": online,
                    "tier": tier,
                    "read_only_hint": bool(ann.read_only_hint),
                    "destructive_hint": bool(ann.destructive_hint),
                    "open_world_hint": bool(ann.open_world_hint),
                    "global_override": global_override,
                    "per_client": per_client,
                }
            )

        _add_tool(ZOS_STATUS_TOOL_NAME, "zos", True, destructive_hint=False, idempotent_hint=True)

        for provider in registry.online_providers():
            try:
                ptools = await provider.list_tools()
            except Exception:
                ptools = []
            for pt in ptools:
                exposed = format_tool_name(provider.namespace, pt.name)
                default_tier: Tier = default_tier_for(provider, pt)
                _add_tool(
                    exposed,
                    provider.namespace,
                    True,
                    destructive_hint=pt.destructive_hint,
                    idempotent_hint=pt.idempotent_hint,
                    default_tier=default_tier,
                )

        # Include seeded offline tools so owner can pre-configure policies even while offline
        for pattern in sorted(tiers):
            if "*" not in pattern and "?" not in pattern and pattern not in seen_names:
                prefix = pattern.split("_", 1)[0] if "_" in pattern else "zos"
                _add_tool(pattern, prefix, False)

        # Collect any wildcard / custom rules so they remain visible and clearable
        custom_rules: list[dict[str, Any]] = []
        client_names = {c["id"]: c["effective_name"] for c in clients}
        for pat, dec in sorted(global_rules.items()):
            if pat not in seen_names:
                custom_rules.append({"client_id": None, "client_name": "*", "pattern": pat, "decision": dec})
        for cid, rules in client_rules_by_id.items():
            for pat, dec in sorted(rules.items()):
                if pat not in seen_names:
                    custom_rules.append(
                        {
                            "client_id": cid,
                            "client_name": client_names.get(cid, str(cid)),
                            "pattern": pat,
                            "decision": dec,
                        }
                    )

        return {
            "clients": clients,
            "tools": merged_tools,
            "custom_rules": custom_rules,
        }

    async def list_events(
        self,
        *,
        before_id: int | None = None,
        client_id: UUID | None = None,
        provider_id: UUID | None = None,
        event_type: str | None = None,
        outcome: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        clamped_limit = max(1, min(int(limit), 100))
        clauses: list[str] = []
        params: list[Any] = []

        if before_id is not None:
            clauses.append("e.id < %s")
            params.append(before_id)
        if client_id is not None:
            clauses.append("e.client_id = %s")
            params.append(client_id)
        if provider_id is not None:
            clauses.append("e.provider_id = %s")
            params.append(provider_id)
        if event_type:
            clauses.append("e.type = %s")
            params.append(event_type)
        if outcome:
            clauses.append("e.outcome = %s")
            params.append(outcome)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(clamped_limit + 1)

        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT
                    e.id,
                    e.created_at,
                    e.type,
                    e.tool,
                    e.decision,
                    e.outcome,
                    e.args_digest,
                    e.client_id,
                    COALESCE(NULLIF(BTRIM(c.display_name), ''), c.name) AS client_name,
                    e.provider_id,
                    pr.slug AS provider_slug
                FROM events e
                LEFT JOIN clients c ON c.id = e.client_id
                LEFT JOIN providers pr ON pr.id = e.provider_id
                {where_sql}
                ORDER BY e.id DESC
                LIMIT %s
                """,
                params,
            )
            rows = [dict(r) for r in await cur.fetchall()]

            cur = await conn.execute(
                """
                SELECT id, COALESCE(NULLIF(BTRIM(display_name), ''), name) AS name
                FROM clients
                ORDER BY name ASC
                """
            )
            filter_clients = [dict(r) for r in await cur.fetchall()]

            cur = await conn.execute("SELECT id, slug FROM providers ORDER BY slug ASC")
            filter_providers = [dict(r) for r in await cur.fetchall()]

            cur = await conn.execute("SELECT DISTINCT type FROM events ORDER BY type ASC")
            filter_types = [str(r["type"]) for r in await cur.fetchall()]

        has_more = len(rows) > clamped_limit
        page = rows[:clamped_limit]
        for row in page:
            digest = row["args_digest"]
            row["args_digest_hex"] = bytes(digest).hex() if digest is not None else ""

        next_before_id = page[-1]["id"] if has_more and page else None
        return {
            "events": page,
            "next_before_id": next_before_id,
            "filter_clients": filter_clients,
            "filter_providers": filter_providers,
            "filter_types": filter_types,
        }
