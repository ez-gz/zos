---
name: zos-connect-client
description: Connect MCP clients (Claude Code, Claude web/mobile, ChatGPT, Gemini, Codex, or headless scripts) to a ZOS /mcp endpoint, unblock OAuth redirect hosts, refresh client tool lists, or disable retired clients. Use whenever onboarding or retiring an agent client on ZOS.
---

# Connecting MCP Clients to ZOS

Walk the user through authenticating an MCP client against `https://my-zos.exe.xyz/mcp` (or `https://zos.<your-domain>/mcp`), approving new OAuth redirect hosts, refreshing tools, and safely retiring clients. Reference docs: [`HOSTING.md`](../../HOSTING.md), [`TESTING.md`](../../TESTING.md), and [`README.md`](../../README.md).

## 1. Choose OAuth 2.1 vs. bearer token

- **Interactive clients (recommended — OAuth 2.1 + PKCE + DCR):** Use for Claude Code, Codex, Claude web/desktop/mobile, ChatGPT, Gemini, and any client supporting MCP OAuth. No static secrets to copy.
  - **Claude Code:**
    ```bash
    claude mcp add --transport http zos https://my-zos.exe.xyz/mcp
    ```
  - **Codex:**
    ```bash
    codex mcp add zos --url https://my-zos.exe.xyz/mcp
    ```
  - **ChatGPT, Claude web/mobile, Gemini:** Add a custom Streamable-HTTP MCP connector pointing at `https://my-zos.exe.xyz/mcp`, then have the human complete OAuth sign-in in the browser.
- **Headless scripts or clients without OAuth (bearer token):** Have the human mint a static bearer token from `/admin/clients` or on the host:
  ```bash
  docker compose --env-file .env -f deploy/docker-compose.yml exec -T zos \
    uv run --no-sync zos client add my-script --bearer
  ```
  Pass `--trust-ceiling untrusted` for low-trust automations (blocks approval-gated tools). Pass `Authorization: Bearer <token>` to `/mcp`. Mint extra tokens with `zos token create <client>` or revoke with `zos token revoke`.

## 2. Unblock new OAuth redirect hosts (e.g. Gemini)

Loopback hosts (`localhost`, `127.0.0.1`, `::1`) plus `chatgpt.com`, `claude.ai`, and `agent.meta.ai` are allowed by default. When a different hosted client (such as Gemini) registers for the first time, `/oauth/register` rejects the unknown redirect host and records a pending entry:

1. Have the human open **`https://my-zos.exe.xyz/admin/clients`**.
2. Review the banner `"<client> tried to connect from <host>"` and verify the domain belongs to the expected client.
3. Click **Allow** (audited), then retry connecting the client. Never blindly allow unrecognized redirect hosts.

## 3. Refresh tools after installing modules or devices

ZOS emits `notifications/tools/list_changed` when modules, connectors, or devices change, but many clients cache the tool list per session:
- In Claude Code / Codex, reconnect the `zos` MCP server or start a new session.
- In ChatGPT / Claude web & mobile, open the connector settings and refresh/reconnect ZOS.
- Verify the client sees expected providers by calling `zos_status` (counts and online states only).

## 4. Retire a client: disable, do not delete

Always prefer **soft-disable** over delete so historical `events` audit attribution and `memory` authorship stay intact:

```bash
docker compose --env-file .env -f deploy/docker-compose.yml exec -T zos \
  uv run --no-sync zos client disable <client-name-or-id>
```

(Or click **Disable** on `/admin/clients`.) Disabling immediately revokes active tokens and blocks future auth. Reserve `zos client delete <oauth-client>` (or **Prune** on `/admin/clients`) strictly for cleaning up unused OAuth DCR registrations that never produced meaningful history.

## Safety rules

- **Never print, log, or ask the human to paste** bearer tokens, OAuth codes, passphrases, or `.env` values into chat.
- **Never impersonate the human** during browser OAuth sign-in or `/admin/clients` redirect-host approval.
- **Live checks report counts and shapes only** (e.g. provider online states and tool counts from `zos_status`).
- **Never send real messages or email** to "test" a newly connected client without the human's explicit OK.
