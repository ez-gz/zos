---
name: zos-host-setup
description: Provision, install, upgrade, back up, or troubleshoot a self-hosted ZOS server on an Ubuntu 24.04 VM or exe.dev. Use when setting up a new ZOS host, choosing an edge mode, running deploy/install.sh, toggling modules, or verifying host health and backups.
---

# ZOS Host Setup

Guide a human through standing up, upgrading, and operating a self-hosted ZOS deployment on Linux. The full reference is [`HOSTING.md`](../../HOSTING.md); backup and host-migration details live in [`TESTING.md`](../../TESTING.md).

## 1. Choose an edge mode

Pick `--edge` before running [`deploy/install.sh`](../../deploy/install.sh). Every public mode uses the allowlist in `deploy/caddy/Caddyfile.allowlist` (blocking `/healthz` and unknown paths with `404`):

- **`exe` (recommended, no domain):** runs `edge-filter` on `:8000` behind exe.dev's managed HTTPS (`https://my-zos.exe.xyz`). VM names must be 5–52 chars (`[a-z][a-z0-9-]+`, so `zos` alone is too short).
- **`caddy` (own domain):** automatic Let's Encrypt TLS on ports `80`/`443` for `--domain zos.<your-domain>`.
- **`cloudflared` (no open inbound ports):** outbound Cloudflare Tunnel routed to `edge-filter:8000` on `zos_edge`.
- **`none` (local/rehearsal):** binds `127.0.0.1:8787` only; reach `/admin` over an SSH tunnel.

## 2. Install (delegate secrets to the human)

Run [`deploy/install.sh`](../../deploy/install.sh) pinned to a release tag (`--ref <tag>`). When running as an agent over SSH, **always pass `--skip-passphrase`** so the human sets the owner passphrase directly:

```bash
curl -fsSL https://raw.githubusercontent.com/ez-gz/zos/<tag>/deploy/install.sh -o /tmp/zos-install.sh
sudo bash /tmp/zos-install.sh --edge exe --ref <tag> --skip-passphrase
```

Then hand these **human-only** steps to the owner:
1. SSH into the host and run `sudo bash /opt/zos/deploy/install.sh` interactively. Because the installer is idempotent and remembers `--edge`/`--domain`/`--ref`, it prompts only for the owner display name (defaulting to the current value; pass `--owner-name "<name>"` to set non-interactively) and missing owner passphrase (twice, hidden), writes the Argon2id hash into `/opt/zos/.env` (or generate one via `zos hash-password` in single quotes), and recreates `zos`.
2. On exe.dev, run `ssh exe.dev share set-public my-zos` from their **local machine** so OAuth and MCP clients can reach `https://my-zos.exe.xyz`.

## 3. Verify health and isolation

Run from the host (report counts and status flags only):

```bash
curl -sf http://127.0.0.1:8787/healthz | python3 -m json.tool
```

Confirm `"ok": true`, `memory` and `inbox` report `"online": true`, Postgres connects as non-superuser `zos_app` (`rolsuper = false`), and `systemctl status zos-backup.timer` is active. See [`HOSTING.md`](../../HOSTING.md) Step 4 for exact commands.

## 4. Upgrades, modules, and backups

- **Upgrade:** `sudo bash /opt/zos/deploy/install.sh --update --ref <tag>` takes an encrypted backup first, runs `zos migrate`, upgrades installed modules while preserving schemas and manual tier/policy overrides, and recreates containers.
- **Reset owner passphrase (👤 human-only, interactive TTY):** SSH into the host and run `sudo bash /opt/zos/deploy/install.sh --reset-passphrase` (or `zos owner set-passphrase --env-file /opt/zos/.env` + recreate `zos`). Prompts twice with hidden input on `/dev/tty` (never accepts a value on argv) and invalidates all active `/admin` sessions.
- **Modules & owner settings:** Manage from `/admin/modules` or via `docker compose --env-file .env -f deploy/docker-compose.yml exec zos uv run --no-sync ...` (CLI mutations sync live to the running ZOS process via Postgres `LISTEN/NOTIFY`; no restart needed):
  - `zos module list --catalog` / `zos module list`
  - `zos module install <slug>` / `zos module upgrade <slug>`
  - `zos module disable <slug>` / `zos module enable <slug>`
  - `zos module uninstall <slug>` (keeps schema unless `--purge` is passed)
  - `zos owner rename "<name>"` (updates MCP server instructions live)
- **Backups & recovery kit:** `zos-backup.timer` runs [`deploy/backup/backup.sh`](../../deploy/backup/backup.sh) nightly into `/var/backups/zos` (AES-256-CBC with `ZOS_BACKUP_KEY`, 14 retained). Set `ZOS_BACKUP_POST_HOOK` (e.g., `rclone copy`) in `.env` for off-box sync, and rehearse restores with [`deploy/backup/restore.sh`](../../deploy/backup/restore.sh). **👤 Human-only:** save the `zosrk1-...` recovery kit shown on interactive install (or re-display on a TTY via `zos recovery-kit show`), and restore keys on a new host with `install.sh --recovery-kit` (prompts on `/dev/tty`, never argv).

## 5. Troubleshooting

- **exe.dev hairpinning:** VMs cannot curl their own `https://my-zos.exe.xyz`; test the allowlist locally against `http://127.0.0.1:8000` (`healthz=404`, `well_known=200`, `mcp=401`), and check public HTTPS from the local machine after `share set-public`.
- **Caddy TLS not ready:** wait a few seconds after first start and check `docker compose ... logs --tail 20 caddy`.
- **Pre-M12 Postgres volumes (`pg_trgm` in `public`):** run `deploy/postgres/migrate-existing-to-app-role.sh` (handled automatically by `deploy/install.sh`) before installing `memory`.

## Safety rules

- **Never print, log, or paste** owner passphrases, tokens, or `.env` contents (`POSTGRES_PASSWORD`, `ZOS_SECRET_KEY`, `ZOS_BACKUP_KEY`) into chat.
- **Report counts and shapes only** from live health, backup, or database checks — never dump personal records.
- **Never send real messages or email** while verifying optional modules without the human's explicit OK.
- **Never work around macOS permissions (TCC)** if later attaching a local Mac device.
