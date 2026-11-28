# ZOS Agent Skills

Client-side [Agent Skills](https://agentskills.io/) that teach coding agents (Claude Code, Codex, and compatible clients) how to stand up, operate, extend, and develop on ZOS. ZOS itself stays strictly behind its MCP interface — nothing here runs on the server.

## Included skills

| Skill | Use when |
|---|---|
| [`zos-host-setup`](zos-host-setup/SKILL.md) | Provisioning, installing, updating, troubleshooting, or backing up a self-hosted ZOS server on a Linux VM or exe.dev. |
| [`zos-connect-client`](zos-connect-client/SKILL.md) | Connecting Claude, ChatGPT, Gemini, Codex, or headless scripts to ZOS `/mcp`, allowing OAuth redirect hosts, refreshing tools, or disabling clients. |
| [`zos-add-device`](zos-add-device/SKILL.md) | Bridging any local stdio MCP server (`uvx mcp-server-time`, `mac-mcp`, `web` browser, or custom) into ZOS via `zos-device` (and optionally Daemons). |
| [`zos-approvals-and-policy`](zos-approvals-and-policy/SKILL.md) | Setting tool tiers or per-client policies, handling sync/async approval prompts, or inspecting the audit log. |
| [`zos-build-app`](zos-build-app/SKILL.md) | Building and iterating on sandboxed web apps with the ZOS `apps` module (`apps_write`, `zos.db`, `apps_data_*`). |
| [`zos-develop`](zos-develop/SKILL.md) | Developing on the `zos` repository: ground rules, tests, modules, devices, SQL migrations, `DECISIONS.md`, and release flow. |

## Install

No installer script — copy the skill directories into your client's skills folder.

### Claude Code

```bash
mkdir -p ~/.claude/skills
cp -r zos/skills/zos-* ~/.claude/skills/
```

*(If you run `cp -r zos/skills/* ~/.claude/skills/`, remove `~/.claude/skills/README.md` afterward.)*

### Codex

Codex discovers user-level Agent Skills from `~/.agents/skills/` (and also checks `~/.codex/skills/`, plus `.agents/skills/` inside a repo):

```bash
mkdir -p ~/.agents/skills
cp -r zos/skills/zos-* ~/.agents/skills/
```

### Syncing across machines with ZOS Files

If you use the optional ZOS `files` module, you can also store skills under `skills/<name>/SKILL.md` in ZOS and pull them onto new machines. See [`modules/files/README.md`](../modules/files/README.md).
