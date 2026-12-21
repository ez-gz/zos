# ZOS Architecture

One-page map of how ZOS fits together. Core owns control-plane concerns only and holds zero domain content; every capability enters through one of three extension seams behind `/mcp`.

```
  Claude Code · Codex · ChatGPT · Phone Claude · any MCP client
   (optional client-side Agent Skills in skills/)
                            │
                            │  OAuth 2.1 (PKCE + DCR) · Streamable-HTTP /mcp
                            ▼
            ┌───────────────────────────────┐
            │    ZOS core (control plane)   │  auth · clients · two-layer policy
            │   /mcp · /admin · /actuator   │  tiers · approvals · audit · catalog
            └───┬───────────┬───────────┬───┘
                │           │           │
                ▼           ▼           ▼
           Connectors    Modules     Devices
          (remote MCP) (containers) (stdio MCP via `zos-device`)
          catalog of 20  MCP + UI    ├─ mac-mcp (satellite, macOS)
                         memory      ├─ web (isolated Chromium)
                         inbox       └─ any local stdio MCP server
                         tasks · files · excalidraw · apps · gmail · gcal · gdrive
                                     (optional macOS menu bar: Daemons)
```

## 1. Core (`src/zos/`)

- **Auth & clients:** Single-owner OAuth 2.1 Authorization Server (PKCE + DCR with DB-backed redirect-host allowlist) plus static bearer tokens (`--trust-ceiling owner | untrusted`). Owner UI (`/admin`) uses its own Argon2id passphrase, signed `HttpOnly` cookie, CSRF, and global rate limiting.
- **Policy, tiers & approvals:** Two-layer enforcement on every call (`visibility` → `allowance chain` → `audit`). Each tool has a global tier (`read`, `write`, `external`) with per-client overrides (`allow`, `require_approval`, `deny`). Approval-gated calls prompt via MCP elicitation or hold/redirect to `/admin/approvals/<id>` (AEAD-encrypted arguments purged on decision or expiry).
- **Channels:** Core-owned `channels_*` provider behind the router. It gives agents a cursor-based event feed (long-poll, session push hints, signed webhooks) and delivers `approval.decided` events for the approval-link path. See [CHANNELS.md](CHANNELS.md).
- **Audit:** Append-only `events` table viewable at `/admin/activity`, storing SHA-256 `args_digest` only — never raw arguments or secrets.
- **Catalog & vault:** Checked-in connector manifests (`catalog/connectors/*.toml`, `manifest_version = 1`), container module manifests (`catalog/modules/*.toml`, `manifest_version = 2`), and an AES-256-GCM credential vault (`ZOS_SECRET_KEY`).

## 2. Three extension types

| Kind | Where it runs | Auth | Reference |
|---|---|---|---|
| **Connector** | Vendor-hosted remote Streamable-HTTP MCP server | ZOS core (MCP OAuth / bearer / none) | [catalog/README.md](catalog/README.md) |
| **Module** | Locked-down Docker container managed by ZOS (`CapDrop: ALL`, isolated `mod_<slug>` Postgres schema, `egress = false` by default) serving MCP + an owner UI proxied at `/admin/m/<slug>/`. Includes `memory`, `inbox`, `tasks`, `files`, `excalidraw`, **`apps`** (sandboxed agent-authored HTML/JS apps + `window.zos.db`), `gmail`, `gcal`, and `gdrive`. | Signed `zos/caller` HMAC envelope; upstream OAuth stays inside the module | [MODULES.md](MODULES.md) |
| **Device** | Any local stdio MCP server on your hardware dialing outbound to `/actuator` through the single generic bridge **`zos-device`** (`device/`). Tools appear as `<slug>_*` while online; tiers default from the server's `ToolAnnotations` (`readOnlyHint: true` → `read`, else `external`). | Per-device bearer token (`zos_a_*`, `0600` config) | [DEVICES.md](DEVICES.md) |

## 3. Client-side skills (`skills/`)

Six portable [Agent Skills](skills/README.md) (`zos-host-setup`, `zos-connect-client`, `zos-add-device`, `zos-approvals-and-policy`, `zos-build-app`, `zos-develop`) copied into Claude Code (`~/.claude/skills/`) or Codex (`~/.agents/skills/`). Nothing about skills runs on the ZOS server.

## 4. Satellite projects

- **[`mac-mcp`](https://github.com/ez-gz/mac-mcp):** Standalone macOS stdio MCP server (Contacts, Messages, lazy tmux shell). Works directly in local clients or behind `zos-device` as ZOS device `mac` (the one documented shared-venv TCC exception).
- **[`Daemons`](https://github.com/ez-gz/daemons):** Standalone macOS menu bar app for managing foreground CLI services or adopting existing LaunchAgents (`{"launchdLabel": "dev.lowercaselabs.zos-device.<slug>"}`) without touching their plists.

## Further reading

- [README.md § Stability](README.md#stability) — Stable client interfaces vs. experimental extension contracts
- [HOSTING.md](HOSTING.md) — Linux server deployment (`deploy/install.sh`, edges, upgrades, backups)
- [INVARIANTS.md](INVARIANTS.md) — Architectural and security invariants mapped to tests
- [MODULES.md](MODULES.md) — Module Contract v1.1 · [DEVICES.md](DEVICES.md) — Bridging local MCP servers
