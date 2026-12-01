# ZOS v3.3.1

A robustness release: no new features. It covers changes since `zos-v3.3.0`.

## Devices

- **One way to run a device:** `zos-device install <slug> [--config PATH] [--load] [--force] -- <command…>` writes a standard LaunchAgent (`dev.lowercaselabs.zos-device.<slug>`). It also writes a 0600 config with a placeholder token when none exists. `zos-device uninstall` and `zos-device list` complete the set.
  - `install` refuses to install a second agent for a slug that is already loaded, unless you pass `--force`.
  - `--env` values go into a world-readable plist. Never put secrets there.
- **Bridge hardening:**
  - Reconnects use capped exponential backoff with jitter.
  - SIGTERM tears down the child process cleanly.
  - A token that ZOS rejects (revoked, disabled or unknown) is a deliberate clean stop. Under launchd (`KeepAlive {SuccessfulExit: false}`) the bridge no longer restarts and hammers the server. In a terminal it exits 3.
- **Web browser device:** `install-web.sh` is now a thin wrapper around `zos-device install web`. Existing `com.zos.web` installs keep working; DEVICES.md describes the optional migration.

## Core

- **Module CLI changes take effect live:** `zos module …`, `zos device …`, catalog/upstream commands and `zos owner rename` notify the running server over Postgres `LISTEN/NOTIFY`. No restart is needed. Notification payloads carry only `{kind, slug, action}`.
- **Owner display name:**
  - `zos owner rename` and `zos owner show` are new.
  - `install.sh` gains `--owner-name` and an interactive prompt.
  - Re-running `zos init` keeps a custom name.
  - MCP instructions refresh live.
- **No double execution:** if an upstream drops mid-call on a write or external tool, ZOS now returns `UPSTREAM_DISCONNECTED_MID_CALL` ("outcome unknown, check before retrying") instead of retrying blindly. Retries happen only for read-tier tools or for connection errors raised before the request was sent.
- **Upstream keepalive:** a ping every 20s marks a dropped upstream offline and reconnects it in the background.
- **Approval sweeper:** expired encrypted approval arguments are purged every 60s, even with no traffic.
- **Fixes:**
  - `module upgrade` fetches the new image before removing the running container.
  - `module upgrade` keeps a module's disabled state.
  - Errors that used to be swallowed are now logged.
  - Orphaned OAuth flow tasks are cancelled.
  - An approval that expires during the hold returns an error instead of a stale link.
- **Tests:** each test session gets its own Postgres database, so concurrent runs in different worktrees no longer collide. The production single-instance lock key is unchanged.

## Docs

- New `ARCHITECTURE.md`: a one-page map of the core, the three extension types (connectors, modules and devices), the skills and the satellite projects.
- INVARIANTS #13 is the device rule: a device is any stdio MCP server, and `zos-device` is the only bridge.

## Upgrade

```bash
sudo bash /opt/zos/zos/deploy/install.sh --update --ref zos-v3.3.1
```

Optionally, move each device to the standard runner with `zos-device install <slug> --config <existing config> -- <command>`. Uninstall or boot out the old LaunchAgent first, since each device token allows only one connection.
