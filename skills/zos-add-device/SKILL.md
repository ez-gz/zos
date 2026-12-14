---
name: zos-add-device
description: Attach any local stdio MCP server to ZOS as a dial-in device using zos-device (including zos-device install/list/uninstall LaunchAgents, a quick clock demo, mac-mcp, the isolated web browser device, or adopting agents in Daemons). Use when exposing local hardware tools through ZOS.
---

# Adding a Local Stdio MCP Server as a ZOS Device

A ZOS device is any local stdio MCP server bridged outbound to `wss://my-zos.exe.xyz/actuator` by `zos-device` (`device/`). Its tools appear as `<slug>_<tool>` while connected and vanish cleanly when stopped. Full reference: [`DEVICES.md`](../../DEVICES.md).

## 1. Standard persistent flow (`zos-device install`)

Install `zos-device` once from `device/` (`uv tool install .`), then use `zos-device` for any stdio MCP server:

1. **Register the device slug** on `https://my-zos.exe.xyz/admin/modules` (**Runs on your machine**) or on the host via `zos device add <slug>` (also `zos device list`, `zos device rotate <slug>`, `zos device disable <slug>`, `zos device enable <slug>`, `zos device remove <slug>`). Slugs match `^[a-z0-9][a-z0-9-]*$` and must not collide with `zos`, modules, or connectors.
2. **Create the LaunchAgent and placeholder `0600` config:**
   ```bash
   zos-device install <slug> -- <stdio-mcp-command...>
   ```
   - Writes `~/Library/LaunchAgents/dev.lowercaselabs.zos-device.<slug>.plist` (`KeepAlive: {SuccessfulExit: false}`, absolute paths only, logs in `~/Library/Logs/zos-device-<slug>.{out,err}.log`) and `~/.zos-device/<slug>.toml` (`chmod 600`) with `REPLACE_WITH_ZOS_DEVICE_TOKEN`.
   - Refuses if an agent for `<slug>` is already loaded (one connection per token) unless `--force` is passed.
   - Prints the `launchctl bootstrap` command and FDA note rather than loading automatically (pass `--load` to bootstrap; if `--load` runs before pasting a real token, it stops cleanly and needs `launchctl kickstart -k gui/$(id -u)/dev.lowercaselabs.zos-device.<slug>` after pasting).
   - Optional flags: `--config PATH`, `--label LABEL`, `--working-dir DIR`, repeatable `--env KEY=VALUE` (**never** put secrets or tokens in `--env` — the plist is world-readable).
3. **Human step:** paste the one-time token (`zos_a_...`) and URL into `~/.zos-device/<slug>.toml` (`chmod 600`), then run the printed `launchctl bootstrap` command (or `launchctl kickstart -k` after rotating a token).
4. **Verify & manage:** run `zos-device list` (shows label, config path, and loaded/running state without reading secrets) and check `/admin/modules` (or `zos_status`). Remove with `zos-device uninstall <slug>` (keeps config unless `--purge`).
5. **Default tiers from MCP hints:** `readOnlyHint: true` → **`read`** (allowed); `readOnlyHint: false` or omitted → **`external`** (approval required; hidden from `untrusted` clients). On a revoked or disabled token, `zos-device` stops cleanly (`exit 0` under `launchd` so `KeepAlive: {SuccessfulExit: false}` does not hammer ZOS; `exit 3` in a TTY or with `--exit-code-on-auth-failure`).

## 2. Recipes

### 2-minute demo (`clock` via `uvx mcp-server-time`)

Register slug `clock`, run `zos-device install clock -- uvx mcp-server-time`, let the human paste the token into `~/.zos-device/clock.toml`, and bootstrap. Tools appear as `clock_get_current_time` and `clock_convert_time` (`read` tier).

### Isolated web browser (`web` via Playwright MCP)

See [`devices/web/README.md`](../../devices/web/README.md) and [`DEVICES.md`](../../DEVICES.md) § 6:
1. Prerequisites: `uv` and Node.js ≥ 20. Register slug `web` in ZOS.
2. From the repo root, run `./deploy/launchd/install-web.sh` (a thin wrapper around `zos-device install web` that pins `@playwright/mcp@0.0.86`, bundled Chromium in `~/.zos-web/browsers`, `~/.zos-web/profile`, and `--no-webmcp --ignore-roots`).
3. **Human steps:** fill `~/.zos-web/config.toml` and bootstrap `dev.lowercaselabs.zos-device.web` (legacy `com.zos.web` keeps working unchanged). Keep all 18 interaction tools at `external`.

### Mac device (`mac` via `mac-mcp` — documented exception)

`mac-mcp` uses its own `./install.sh --zos` because reading Messages/Contacts requires a dedicated single-interpreter venv (`~/.mac-mcp/python/bin/python3.12`) for macOS Full Disk Access. See [`ez-gz/mac-mcp`](https://github.com/ez-gz/mac-mcp) and [`DEVICES.md`](../../DEVICES.md) § 5 (`brew install uv tmux`, slug `mac`, `dev.lowercaselabs.mac-mcp`, `Mac MCP Send Message.shortcut`).

### Optional: adopt in the Daemons menu bar app

In [`ez-gz/daemons`](https://github.com/ez-gz/daemons), create `~/.daemons/<slug>.json` pointing at any `zos-device` LaunchAgent without touching its plist:

```json
{"name": "Clock Device", "launchdLabel": "dev.lowercaselabs.zos-device.clock"}
```

## Safety rules

- **Never print, log, or ask for device tokens** in chat, and **never pass secrets via `--env`** (plists are world-readable; tokens belong only in the `0600` TOML config).
- **Never bypass or work around macOS TCC** (Full Disk Access, Automation, or Shortcuts prompts); always delegate grants to the human.
- **Never run real `mac_messages_send` or browser actions** without the human's explicit OK; verify connections with read-only counts/shapes only.
