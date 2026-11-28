---
name: zos-add-device
description: Attach any local stdio MCP server to ZOS as a dial-in device using zos-device, including a quick clock demo, mac-mcp, the isolated web browser device, or managing device bridges with macOS LaunchAgents and the Daemons menu bar app. Use when exposing local hardware tools through ZOS.
---

# Adding a Local Stdio MCP Server as a ZOS Device

A ZOS device is any local stdio MCP server bridged outbound to `wss://my-zos.exe.xyz/actuator` by `zos-device` (`device/`). Its tools appear as `<slug>_<tool>` while connected and vanish cleanly when stopped. Full reference: [`DEVICES.md`](../../DEVICES.md).

## 1. Standard flow (any stdio MCP server)

1. **Register the device slug** on `https://my-zos.exe.xyz/admin/modules` (**Runs on your machine**) or on the host via `zos device add <slug>` (also `zos device list`, `zos device rotate <slug>`, `zos device disable <slug>`, `zos device enable <slug>`, `zos device remove <slug>`). Slugs match `^[a-z0-9][a-z0-9-]*$` and must not collide with `zos`, modules, or connectors.
2. **Write a `0600` TOML config with a placeholder token** so the secret never enters chat or shell history:
   ```toml
   url = "wss://my-zos.exe.xyz/actuator"
   token = "REPLACE_WITH_ZOS_DEVICE_TOKEN"
   ```
   Have the **human** paste the one-time token (`zos_a_...`) directly into the file.
3. **Run `zos-device`** (install once from `device/` via `uv tool install .`):
   ```bash
   zos-device --config ~/.config/zos-clock.toml -- <your-stdio-mcp-command...>
   ```
4. **Verify:** Refresh `/admin/modules` (or call `zos_status`) and confirm `<slug>` is **`online`** with the expected tool count.
5. **Default tiers from MCP hints:** ZOS reads each tool's standard `ToolAnnotations` with zero server-side manifest:
   - `readOnlyHint: true` → **`read`** (allowed by default).
   - `readOnlyHint: false` or omitted → **`external`** (requires owner approval; hidden from `untrusted` clients).

## 2. Recipes

### 2-minute demo (`clock` via `uvx mcp-server-time`)

Register slug `clock`, write `~/.config/zos-clock.toml` (`chmod 600`) with placeholder token for the human to fill in, and run:

```bash
zos-device --config ~/.config/zos-clock.toml -- uvx mcp-server-time
```

Tools appear as `clock_get_current_time` and `clock_convert_time` (read-only).

### Mac device (`mac` via `mac-mcp`)

See [`mac-mcp/README.md`](../../../mac-mcp/README.md) and [`DEVICES.md`](../../DEVICES.md) § 5:
1. Ensure prerequisites: `brew install uv tmux` (`shell_run` lazily starts `tmux -L mac-mcp`).
2. Register slug `mac` in ZOS.
3. From `mac-mcp/`, run `./install.sh --zos` (installs `mac-mcp` and `zos-device` into one `~/.mac-mcp/venv`, writes `~/.mac-mcp/zos-device.toml` with a placeholder, and installs `~/Library/LaunchAgents/dev.lowercaselabs.mac-mcp.plist`).
4. **Human steps:** paste the token into `~/.mac-mcp/zos-device.toml`, grant Full Disk Access to `~/.mac-mcp/python/bin/python3.12`, import `mac-mcp/shortcuts/Mac MCP Send Message.shortcut` for 1:1 sends, and bootstrap `dev.lowercaselabs.mac-mcp`.

### Isolated web browser (`web` via Playwright MCP)

See [`devices/web/README.md`](../../devices/web/README.md) and [`DEVICES.md`](../../DEVICES.md) § 6:
1. Prerequisites: `uv` and Node.js ≥ 20. Register slug `web` in ZOS.
2. From `zos/`, run `./deploy/launchd/install-web.sh`.
3. **Human steps:** fill `~/.zos-web/config.toml` and bootstrap `com.zos.web`. Keep all 18 interaction tools at `external` (prompt-injection boundary).

### Optional: manage from the Daemons menu bar app

If the human uses [`daemons/README.md`](../../../daemons/README.md), add a JSON file in `~/.daemons/`:
- **Foreground CLI bridge:** set `"command": ["/path/to/zos-device", "--config", "/path/to/device.toml", "--", ...]` with `"restartOnFailure": true`.
- **Existing LaunchAgent:** set `"launchdLabel": "dev.lowercaselabs.mac-mcp"` (or `"com.zos.web"`) so Daemons displays status, logs, Start/Stop/Restart without modifying the plist.

## Safety rules

- **Never print, log, or ask for device tokens** in chat — always write a placeholder and let the human paste the token into the `0600` file.
- **Never bypass or work around macOS TCC** (Full Disk Access, Automation, or Shortcuts prompts); always delegate grants to the human.
- **Never run real `mac_messages_send` or browser actions** without the human's explicit OK; verify connections with read-only counts/shapes only.
