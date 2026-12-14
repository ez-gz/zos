# ZOS v3.4.0

ZOS now lives in its own repository, [`ez-gz/zos`](https://github.com/ez-gz/zos), under the MIT license. This release is ready for self-hosting. It covers changes since `zos-v3.3.2`, which was released from `zamborg/lowercaseLabs`.

## New home

- **Repositories:**
  - `ez-gz/zos` (core, device bridge, web device, modules, catalog and skills)
  - [`ez-gz/mac-mcp`](https://github.com/ez-gz/mac-mcp)
  - [`ez-gz/daemons`](https://github.com/ez-gz/daemons)

  All three keep their full history.
- **Install path** is now `/opt/zos` (it was `/opt/zos/zos`).
- **Images** are published as `ghcr.io/ez-gz/zos*`.
- **Release tags** are plain `vX.Y.Z` from now on. The old `zos-v*` tags are kept for history.
- **License:** MIT.

## Self-hosting

- **Passphrase reset:** `sudo bash /opt/zos/deploy/install.sh --reset-passphrase` prompts on the terminal with hidden input, asks twice, updates `.env` and restarts ZOS. Resetting the passphrase signs out every existing `/admin` session.
- **Recovery kit:** a single versioned string (`zosrk1-…`) that holds the vault and backup keys.
  - An interactive install shows it once. To show it again, run `zos recovery-kit show`; it only works in an interactive terminal.
  - `install.sh --recovery-kit` restores the keys on a fresh host, and refuses to overwrite different keys that are already set.
  - Keep it in your password manager. Without it, backups and saved credentials can't be recovered.
- **Stability:** a new section in the README says which interfaces are stable and which are experimental.
  - **Stable:** the MCP endpoint, OAuth, and the core and default-module tool names.
  - **Experimental:** the module contract, the device protocol, the catalog and apps manifests, and channels.

## Also included

- **Channels (ZCH1, experimental):** a core event feed with subscriptions, plus `approval.decided` events (migration 0012). See `CHANNELS.md`.

## Install or upgrade

New hosts: follow [HOSTING.md](HOSTING.md).

Moving a host from `zamborg/lowercaseLabs` (`/opt/zos/zos`):
1. Take a backup.
2. Clone `ez-gz/zos` at `v3.4.0` into `/opt/zos`.
3. Move `.env` to `/opt/zos/.env` (mode 0600).
4. Run `sudo bash /opt/zos/deploy/install.sh --update --ref v3.4.0 --repo https://github.com/ez-gz/zos.git`. Without `--repo`, the installer reuses the saved lowercaseLabs URL from `.env`.

Docker volumes carry over, because the Compose project name is unchanged. You'll need to sign in to `/admin` again once.
