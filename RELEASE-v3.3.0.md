# ZOS v3.3.0

Release notes covering changes since `zos-v3.2.8`.

## New features

- **Apps module (`apps` v0.1.0):** Optional container module (`modules/apps/`, `egress = false`) that lets agents publish interactive HTML/CSS/JS web apps via `apps_write` and share state with `apps_data_*` (8 signed MCP tools total). Apps render behind owner auth at `/admin/m/apps/<name>/` inside an opaque-origin sandboxed iframe with strict CSP and an injected `window.zos.db` document SDK (`get`/`put`/`delete`/`query`/`subscribe`).
- **Agent Skills (`zos/skills/`):** Six client-side [Agent Skills](skills/README.md) (`zos-host-setup`, `zos-connect-client`, `zos-add-device`, `zos-approvals-and-policy`, `zos-build-app`, `zos-develop`) for Claude Code (`~/.claude/skills/`) and Codex (`~/.agents/skills/`), validated by `tests/test_skills.py`.
- **Provider-grouped `/admin/policy` UI:** Tools are bundled by provider slug (online first, then alphabetical) inside native no-JS `<details>`/`<summary>` sections showing provider kind, offline badge, tool count, compact tier mix, and overrides badge, with fixed aligned columns across tables and `?open=all|none|<slug>` controls.

## Changes

- **Standalone `mac-mcp` (v0.4.0) carve-out:** Moved `zos/devices/mac/` to top-level `lowercaseLabs/mac-mcp/` (`mac_mcp` package, `mac-mcp` console script, `~/.mac-mcp/` state dir, standalone and `--zos` installer, own CI workflow `.github/workflows/mac-mcp.yml`). All 7 tool names, schemas, and annotations are unchanged (still exposed as `mac_*` in ZOS).
  - Replaced `com.zos.actuator` + `com.zos.tmux` with a single `dev.lowercaselabs.mac-mcp` LaunchAgent sharing one `~/.mac-mcp/venv` backed by `~/.mac-mcp/python/bin/python3.12`.
  - `shell_run` resolves an absolute `tmux` path at install and lazily starts `tmux -L mac-mcp` on first use.
  - Shipped freshly signed `mac-mcp/shortcuts/Mac MCP Send Message.shortcut` while keeping automatic fallback to an existing `ZOS Send Message` Shortcut.
- **Removed dead laptop-hosting launchd files:** Deleted `zos/deploy/launchd/com.zos.{actuator,tmux,cloudflared,backup}.plist` and `zos/deploy/launchd/install.sh` along with laptop tunnel/backup docs. Kept `install-web.sh`, `devices/web/`, `deploy/backup/{backup,restore}.sh`, and `deploy/systemd/zos-backup.*`.
- **Owner-neutral MCP instructions:** The default `instructions` sent in `initialize` now name the owner principal's `display_name` (falling back to "the owner") instead of a hardcoded name. They're resolved at startup, so restart after renaming the owner. `ZOS_INSTRUCTIONS_FILE` still overrides them.
- **Installer hardening:** `deploy/install.sh` now requires digest pins for `ZOS_IMAGE_EXCALIDRAW` and `ZOS_IMAGE_APPS`, like the other module images. CI and module tests use `TEST_DATABASE_URL` consistently.
- **Docs alignment:** Updated release refs to `zos-v3.3.0`, fixed `/admin/audit` → `/admin/activity` in `HOSTING.md` and `zos-approvals-and-policy`, and marked legacy V1/V2 planning docs (`RESUME.md`, `V2.md`, `PLAN.md`) as historical.

## Upgrade notes

1. **Upgrade your ZOS host** (takes an encrypted backup first and preserves schemas/secrets/overrides):
   ```bash
   sudo bash /opt/zos/zos/deploy/install.sh --update --ref zos-v3.3.0
   ```
2. **Optional — install the `apps` module:** Open `/admin/modules` and click **Install** on **Apps**, or run `zos module install apps`.
3. **Optional — install client-side Agent Skills:**
   ```bash
   cp -r zos/skills/zos-* ~/.claude/skills/   # Claude Code
   cp -r zos/skills/zos-* ~/.agents/skills/   # Codex
   ```

## Mac migration (`com.zos.actuator` → `dev.lowercaselabs.mac-mcp`)

Run `./install.sh --zos` from `mac-mcp/` (requires `brew install uv tmux`). It detects legacy `com.zos.actuator` without touching it; switch over with:

1. Boot out the old agent(s):
   ```bash
   launchctl bootout gui/$(id -u)/com.zos.actuator || true
   launchctl bootout gui/$(id -u)/com.zos.tmux || true
   ```
2. Remove the old plist(s):
   ```bash
   rm -f ~/Library/LaunchAgents/com.zos.actuator.plist ~/Library/LaunchAgents/com.zos.tmux.plist
   ```
3. Copy your `url` and `token` into `~/.mac-mcp/zos-device.toml` (`chmod 600`).
4. Grant **Full Disk Access** to `~/.mac-mcp/python/bin/python3.12`.
5. Start the new agent:
   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/dev.lowercaselabs.mac-mcp.plist
   ```
6. Re-check Shortcuts **Always Allow** on the first send (an existing `ZOS Send Message` Shortcut keeps working automatically, or import `mac-mcp/shortcuts/Mac MCP Send Message.shortcut`).
