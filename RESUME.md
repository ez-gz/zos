# ZOS — Current Status & Handoff

> **Historical (V1 snapshot):** This handoff note captures the original V1 milestone and is superseded by V3 (`zos-v3.3.0`). For current status, hosting, and architecture, see [README.md](README.md), [HOSTING.md](HOSTING.md), and [DECISIONS.md](DECISIONS.md).

Read [README.md](README.md) for the user-facing overview and [PLAN.md](PLAN.md) for architecture details.

## What exists now (V1 shipped)

ZOS V1 is complete, running self-hosted on Docker Compose + Postgres 17 behind a Cloudflare Named Tunnel, and verified end-to-end across desktop CLI clients, ChatGPT, and mobile Claude:

- **Core MCP server & OAuth 2.1 AS:** Streamable-HTTP MCP at `/mcp`, PKCE + DCR (with redirect allowlist, hourly rate limit, and client cap), bearer token fallback, client soft-disable (`zos client disable`), and spec-native `InitializeResult.instructions`.
- **Hosted memory:** `memory_put`, `memory_get`, `memory_search`, `memory_list`, `memory_delete` with author attribution and host memory import (`deploy/scripts/import-memories.sh`).
- **Google upstream:** Shared encrypted Google credential backing `gcal` (hot-switchable `api | mcp`) and `gmail` (REST search/read/MIME-threaded send).
- **Mac device (`../mac-mcp/`):** Standalone macOS stdio MCP server (bridged to ZOS via `zos-device` on a dedicated Python 3.12 copy at `~/.mac-mcp/python/bin/python3.12`) exposing Contacts, Messages, and `mac_shell_run` (isolated `tmux -L mac-mcp`).
- **Routed remote MCPs & connector catalog (`catalog/`):** Register any Streamable-HTTP remote MCP (`none`, `bearer`, `oauth`) or install from 20 empirically verified manifests in `catalog/connectors/*.toml` (nothing installed by default).
- **Policy & async approvals:** Tool tiers (`read | write | external`), per-client overrides, MCP elicitation when supported, and AEAD-encrypted async approvals (`/admin/approvals/<id>`) for non-elicitation clients (phones, ChatGPT).
- **Owner admin dashboard (`/admin`):** Overview, Approvals, MCP Servers, Clients, Tools & Policy, and Activity audit log.
- **Encrypted nightly backups:** `deploy/backup/backup.sh` and `deploy/backup/restore.sh` with systemd timer (`deploy/systemd/zos-backup.*`) and Overview status card.

## How to run, onboard, and operate

1. **Deploy / start locally:** copy `.env.example` → `.env`, fill secrets, run `docker compose --env-file .env -f deploy/docker-compose.yml up -d --build`, then `zos init`. See [README.md](README.md) for the quickstart and [TESTING.md](TESTING.md) for the full operations runbook.
2. **Mac device:** run `../mac-mcp/install.sh --zos`, grant Full Disk Access to `~/.mac-mcp/python/bin/python3.12`, set the token from `zos device add mac` in `~/.mac-mcp/zos-device.toml`, and load `dev.lowercaselabs.mac-mcp`. See [DEVICES.md](DEVICES.md) and [../mac-mcp/README.md](../mac-mcp/README.md).
3. **Public exposure:** configure Cloudflare Named Tunnel (`deploy/cloudflared/config.yml.example`) or see [HOSTING.md](HOSTING.md).
4. **Tests & lint:**
   ```bash
   uv run ruff check && uv run pytest
   (cd device && uv run ruff check && uv run pytest)
   (cd ../mac-mcp && uv run ruff check && uv run pytest)
   ```

## Next direction

[V2.md](V2.md) outlines the unscheduled V2 direction (repackaging services as installable modules, chat, whiteboard, app hosting, skills, and files). Do not expand scope without an explicit decision recorded in [DECISIONS.md](DECISIONS.md).
