"""Integration tests for ZCL1: tell clients apart, rename (display_name), and confirm-delete."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import secrets
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from argon2 import PasswordHasher
from typer.testing import CliRunner

from tests.conftest import get_test_database_url
from zos import cli as zos_cli
from zos.admin_service import AdminService
from zos.app import create_app
from zos.config import Settings
from zos.db.queries import init_principal_and_space
from zos.vault import generate_secret_key


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None, "csrf_token hidden input not found"
    return m.group(1)


def _extract_hidden_inputs(html_text: str) -> dict[str, str]:
    return dict(
        re.findall(
            r'<input[^>]*type="hidden"[^>]*name="([^"]+)"[^>]*value="([^"]*)"',
            html_text,
        )
    )


async def _pkce_authorize_and_exchange(
    client: httpx.AsyncClient,
    *,
    oauth_client_id: str,
    redirect_uri: str,
    owner_pw: str,
    resource: str = "http://localhost:8787",
) -> dict[str, str]:
    verifier = secrets.token_urlsafe(32)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )
    r_get = await client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": oauth_client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st-1",
            "resource": resource,
        },
    )
    assert r_get.status_code == 200, r_get.text
    hidden = _extract_hidden_inputs(r_get.text)
    r_post = await client.post(
        "/oauth/authorize",
        data={**hidden, "passphrase": owner_pw, "decision": "approve"},
    )
    assert r_post.status_code == 302, r_post.text
    code = parse_qs(urlparse(r_post.headers["location"]).query)["code"][0]

    r_tok = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": oauth_client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "resource": resource,
        },
    )
    assert r_tok.status_code == 200, r_tok.text
    return r_tok.json()


def _mcp_init_payload() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "probe", "version": "0.1"},
        },
    }


async def test_zcl1_tell_clients_apart_fields_and_ui(db_pool) -> None:
    """Client list exposes short_id, created_at, and redirect_hosts so duplicate names are distinguishable."""
    await init_principal_and_space(db_pool, principal_slug="owner")
    owner_pw = "zcl1-tell-apart-pw"
    cfg = Settings(
        database_url=get_test_database_url(),
        zos_base_url="http://localhost:8787",
        zos_secret_key=generate_secret_key(),
        zos_owner_password_hash=PasswordHasher().hash(owner_pw),
    )
    app = create_app(cfg, run_migrations_on_startup=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost:8787",
            follow_redirects=False,
        ) as client,
    ):
        # Register two distinct OAuth clients with the exact same name "Claude"
        r1 = await client.post(
            "/oauth/register",
            json={
                "client_name": "Claude",
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert r1.status_code == 201, r1.text
        c1_oid = r1.json()["client_id"]

        r2 = await client.post(
            "/oauth/register",
            json={
                "client_name": "Claude",
                "redirect_uris": ["http://127.0.0.1:41234/callback"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert r2.status_code == 201, r2.text
        c2_oid = r2.json()["client_id"]

        svc = AdminService(db_pool)
        await svc.register_bearer_client(name="cli-script", trust_ceiling="owner")

        rows = await svc.list_clients()
        by_oid = {r["oauth_client_id"]: r for r in rows if r["oauth_client_id"]}
        assert c1_oid in by_oid and c2_oid in by_oid
        c1, c2 = by_oid[c1_oid], by_oid[c2_oid]
        bearer = next(r for r in rows if r["kind"] == "bearer")

        # Required list fields: short_id, created_at, redirect_hosts, plus existing last_seen_at & active_token_count
        assert c1["short_id"] and c2["short_id"] and c1["short_id"] != c2["short_id"]
        assert c1["short_id"] in c1_oid
        assert c1["created_at"] is not None and c2["created_at"] is not None
        assert c1["redirect_hosts"] == ["claude.ai"]
        assert c2["redirect_hosts"] == ["127.0.0.1"]
        assert bearer["redirect_hosts"] == []
        assert bearer["short_id"] == str(bearer["id"])[:8]
        assert "last_seen_at" in c1 and "active_token_count" in c1
        assert c1["display_name"] is None
        assert c1["effective_name"] == "Claude"

        # UI check on /admin/clients
        assert (await client.post("/admin/login", data={"passphrase": owner_pw})).status_code == 303
        r_page = await client.get("/admin/clients")
        assert r_page.status_code == 200
        html = r_page.text

        assert "Created" in html
        assert "Last seen" in html
        assert "Tokens" in html
        assert c1["short_id"] in html
        assert c2["short_id"] in html
        assert "claude.ai" in html
        assert "127.0.0.1" in html
        # "Prune" replaced by confirmed "Delete" for OAuth; bearer keeps "Disable"
        assert ">Prune<" not in html
        assert ">Delete</summary>" in html
        assert "Delete client" in html
        assert ">Disable<" in html


async def test_zcl1_rename_persists_displays_audits_and_survives_reregistration(
    db_pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner display_name overrides UI name, keeps registered name secondary, audits, and survives DCR/re-auth."""
    await init_principal_and_space(db_pool, principal_slug="owner")
    owner_pw = "zcl1-rename-pw"
    db_url = get_test_database_url()
    cfg = Settings(
        database_url=db_url,
        zos_base_url="http://localhost:8787",
        zos_secret_key=generate_secret_key(),
        zos_owner_password_hash=PasswordHasher().hash(owner_pw),
    )
    app = create_app(cfg, run_migrations_on_startup=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost:8787",
            follow_redirects=False,
        ) as client,
    ):
        r1 = await client.post(
            "/oauth/register",
            json={
                "client_name": "Claude",
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert r1.status_code == 201
        c1_oid = r1.json()["client_id"]

        r2 = await client.post(
            "/oauth/register",
            json={
                "client_name": "Claude",
                "redirect_uris": ["http://127.0.0.1:45555/callback"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert r2.status_code == 201
        c2_oid = r2.json()["client_id"]

        svc = AdminService(db_pool)
        clients_before = {c["oauth_client_id"]: c for c in await svc.list_clients()}
        c1_id = str(clients_before[c1_oid]["id"])
        c2_id = str(clients_before[c2_oid]["id"])

        # Login to /admin
        assert (await client.post("/admin/login", data={"passphrase": owner_pw})).status_code == 303
        r_page = await client.get("/admin/clients")
        csrf = _extract_csrf(r_page.text)

        # Missing CSRF rejected
        r_no_csrf = await client.post(
            "/admin/clients/rename",
            data={"client_id": c1_id, "display_name": "Claude iPhone"},
        )
        assert r_no_csrf.status_code == 403

        # Rename c1 via UI form
        r_ren = await client.post(
            "/admin/clients/rename",
            data={"csrf_token": csrf, "client_id": c1_id, "display_name": "Claude iPhone"},
        )
        assert r_ren.status_code == 200
        assert "<strong>Claude iPhone</strong>" in r_ren.text
        assert "registered as Claude" in r_ren.text

        # Check DB persistence + audit event client.renamed
        async with db_pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT name, display_name FROM clients WHERE id = %s",
                    (c1_id,),
                )
            ).fetchone()
            assert row is not None
            assert row["name"] == "Claude"
            assert row["display_name"] == "Claude iPhone"

            ev = await (
                await conn.execute(
                    "SELECT client_id, payload FROM events WHERE type = 'client.renamed' ORDER BY id DESC LIMIT 1"
                )
            ).fetchone()
            assert ev is not None
            assert str(ev["client_id"]) == c1_id
            assert ev["payload"]["old_display_name"] is None
            assert ev["payload"]["new_display_name"] == "Claude iPhone"
            assert ev["payload"]["registered_name"] == "Claude"

        # Policy page also reflects the owner display name
        r_pol = await client.get("/admin/policy")
        assert r_pol.status_code == 200
        assert "Claude iPhone" in r_pol.text

        # DCR re-registration of another "Claude" client must NOT clobber c1's display_name
        r3 = await client.post(
            "/oauth/register",
            json={
                "client_name": "Claude",
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert r3.status_code == 201

        # Re-authorizing and refreshing tokens on c1 must NOT clobber c1's display_name
        toks = await _pkce_authorize_and_exchange(
            client,
            oauth_client_id=c1_oid,
            redirect_uri="https://claude.ai/api/mcp/auth_callback",
            owner_pw=owner_pw,
        )
        r_ref = await client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": toks["refresh_token"],
                "client_id": c1_oid,
                "resource": "http://localhost:8787",
            },
        )
        assert r_ref.status_code == 200

        after_list = {str(c["id"]): c for c in await svc.list_clients()}
        assert after_list[c1_id]["display_name"] == "Claude iPhone"
        assert after_list[c1_id]["effective_name"] == "Claude iPhone"
        assert after_list[c1_id]["name"] == "Claude"
        assert after_list[c2_id]["display_name"] is None

        # Clearing display name resets back to registered name
        r_clear = await client.post(
            "/admin/clients/rename",
            data={"csrf_token": csrf, "client_id": c1_id, "display_name": "   "},
        )
        assert r_clear.status_code == 200
        cleared = {str(c["id"]): c for c in await svc.list_clients()}[c1_id]
        assert cleared["display_name"] is None
        assert cleared["effective_name"] == "Claude"

    # CLI `zos client rename` works too
    monkeypatch.setenv("DATABASE_URL", db_url)
    runner = CliRunner()
    res = await asyncio.to_thread(
        runner.invoke, zos_cli.app, ["client", "rename", c2_id, "Claude Code Laptop"]
    )
    assert res.exit_code == 0, res.output
    cli_updated = {str(c["id"]): c for c in await AdminService(db_pool).list_clients()}[c2_id]
    assert cli_updated["display_name"] == "Claude Code Laptop"


async def test_zcl1_delete_oauth_client_revokes_tokens_and_rejects_mcp_401(db_pool) -> None:
    """Deleting an OAuth client removes registration + access/refresh tokens; old tokens get 401 at /mcp."""
    await init_principal_and_space(db_pool, principal_slug="owner")
    owner_pw = "zcl1-delete-pw"
    cfg = Settings(
        database_url=get_test_database_url(),
        zos_base_url="http://localhost:8787",
        zos_secret_key=generate_secret_key(),
        zos_owner_password_hash=PasswordHasher().hash(owner_pw),
    )
    app = create_app(cfg, run_migrations_on_startup=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost:8787",
            follow_redirects=False,
        ) as client,
    ):
        r_reg = await client.post(
            "/oauth/register",
            json={
                "client_name": "Claude",
                "redirect_uris": ["http://127.0.0.1:41999/cb"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert r_reg.status_code == 201
        oid = r_reg.json()["client_id"]

        toks = await _pkce_authorize_and_exchange(
            client,
            oauth_client_id=oid,
            redirect_uri="http://127.0.0.1:41999/cb",
            owner_pw=owner_pw,
        )
        access_token = toks["access_token"]
        refresh_token = toks["refresh_token"]

        # Sanity check: access token works at /mcp before deletion
        r_mcp_before = await client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json, text/event-stream",
            },
            json=_mcp_init_payload(),
        )
        assert r_mcp_before.status_code == 200, r_mcp_before.text

        svc = AdminService(db_pool)
        c_row = next(c for c in await svc.list_clients() if c["oauth_client_id"] == oid)
        cid = str(c_row["id"])
        assert int(c_row["active_token_count"]) == 2  # access + refresh

        # Also create a bearer client to verify bearer delete is rejected
        bearer_res = await svc.register_bearer_client(name="keep-bearer", trust_ceiling="owner")
        bearer_id = str(bearer_res["client"]["id"])

        # Log into /admin and delete the OAuth client
        assert (await client.post("/admin/login", data={"passphrase": owner_pw})).status_code == 303
        r_page = await client.get("/admin/clients")
        csrf = _extract_csrf(r_page.text)
        assert '<details class="disclose"><summary class="btn ghost sm">Delete</summary>' in r_page.text

        # Missing CSRF rejected
        assert (await client.post("/admin/clients/delete", data={"client_id": cid})).status_code == 403

        # Delete OAuth client
        r_del = await client.post(
            "/admin/clients/delete",
            data={"csrf_token": csrf, "client_id": cid},
        )
        assert r_del.status_code == 200
        assert "Deleted OAuth client" in r_del.text

        # Client row and all its tokens (access + refresh) and oauth_codes are gone
        async with db_pool.connection() as conn:
            c_left = await (
                await conn.execute("SELECT 1 FROM clients WHERE id = %s", (cid,))
            ).fetchone()
            assert c_left is None
            t_left = await (
                await conn.execute("SELECT COUNT(*) AS cnt FROM tokens WHERE client_id = %s", (cid,))
            ).fetchone()
            assert t_left is not None and int(t_left["cnt"]) == 0
            code_left = await (
                await conn.execute("SELECT COUNT(*) AS cnt FROM oauth_codes WHERE client_id = %s", (cid,))
            ).fetchone()
            assert code_left is not None and int(code_left["cnt"]) == 0

            ev = await (
                await conn.execute(
                    "SELECT payload FROM events WHERE type = 'client.deleted' ORDER BY id DESC LIMIT 1"
                )
            ).fetchone()
            assert ev is not None
            assert ev["payload"]["deleted_client_id"] == cid

        # Subsequent /mcp call with the old access token MUST return 401
        r_mcp_after = await client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json, text/event-stream",
            },
            json=_mcp_init_payload(),
        )
        assert r_mcp_after.status_code == 401
        assert "Bearer" in r_mcp_after.headers.get("www-authenticate", "")

        # Old refresh token MUST be rejected at /oauth/token
        r_refresh_after = await client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": oid,
                "resource": "http://localhost:8787",
            },
        )
        assert r_refresh_after.status_code in (400, 401)

        # Old client_id MUST NOT be usable at /oauth/authorize (must re-register)
        r_auth_after = await client.get(
            "/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": oid,
                "redirect_uri": "http://127.0.0.1:41999/cb",
                "code_challenge": "abc",
                "code_challenge_method": "S256",
            },
        )
        assert r_auth_after.status_code == 400

        # Bearer client cannot be deleted via delete_oauth_client
        with pytest.raises(ValueError, match="Only OAuth clients"):
            await svc.delete_oauth_client(client_identifier=bearer_id)
