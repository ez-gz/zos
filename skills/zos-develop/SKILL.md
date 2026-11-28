---
name: zos-develop
description: Develop on the lowercaseLabs/zos repository (and sibling mac-mcp package). Use when editing ZOS core, adding a container module or device, writing SQL migrations, running test suites, logging DECISIONS.md entries, or preparing release-ready changes.
---

# Developing on ZOS

Read [`AGENTS.md`](../../AGENTS.md), [`PLAN.md`](../../PLAN.md), [`SCHEMA.md`](../../SCHEMA.md), and [`BUILD.md`](../../BUILD.md) before changing code.

## 1. Ground rules (non-negotiable)

- **Stay behind the MCP boundary:** ZOS is the control plane behind `/mcp` and `/admin` — never build agent runtimes, channels, schedulers, prompts/resources, or items from `later/`.
- **Build to the MCP spec:** Use `mcp.server.lowlevel.Server` (not `FastMCP`) so tool lists are dynamic per client and calls receive `CallContext`. Verify SDK APIs against installed `mcp` source.
- **Strict module boundary:** `src/zos/` never imports module code; modules never import `zos` (enforced by [`tests/unit/test_invariants.py`](../../tests/unit/test_invariants.py)). Copy [`zos_module_sdk/caller.py`](../../zos_module_sdk/caller.py) for HMAC caller verification.
- **Record decisions:** Log every unsettled design choice or divergence in [`DECISIONS.md`](../../DECISIONS.md) (date, decision, why, impact).
- **Git hygiene:** Work on a feature branch (prefer a separate `git worktree`), commit per logical task with green tests. **Never push, tag, open PRs, or merge unless asked.**

## 2. Running checks

Start a disposable Postgres 17 test container on `127.0.0.1:55432` (never touch a live volume — see [`TESTING.md`](../../TESTING.md) § 12), then run `uv run ruff check` and `uv run pytest` for every touched package:

```bash
# Core (from zos/)
ZOS_TEST_DATABASE_URL=postgresql://zos:zos@127.0.0.1:55432/zos_test uv run ruff check
ZOS_TEST_DATABASE_URL=postgresql://zos:zos@127.0.0.1:55432/zos_test uv run pytest

# Device bridge, web device, standalone mac-mcp, and modules
(cd zos/device && uv run ruff check && uv run pytest)
(cd zos/devices/web && uv run ruff check && uv run pytest)
(cd mac-mcp && uv run ruff check && uv run pytest)
(cd zos/modules/<slug> && uv run ruff check && uv run pytest)
```

Every task must end with `ruff check` and `pytest` green.

## 3. Adding a container module

Follow Module Contract v1.1 in [`MODULES.md`](../../MODULES.md) and [`catalog/README.md`](../../catalog/README.md). Use `modules/excalidraw/` or `modules/apps/` as templates:
1. Build a standalone package under `modules/<slug>/` serving Streamable-HTTP MCP on `MCP_PORT` and an owner UI on `UI_PORT` with zero `zos` imports.
2. Verify `params._meta["zos/caller"]` on MCP calls (refusing unsigned system calls and reserved `owner` identity over MCP) and `X-ZOS-Caller` / `X-ZOS-Caller-Signature` on UI requests; prefix links, redirects, and CSRF cookies with `X-Forwarded-Prefix`.
3. **Owner-visibility rule:** every stateful module must expose **all** of its underlying state at `/admin/m/<slug>/` without mutating per-client state on owner reads.
4. Keep `[network] egress = false` unless outbound internet access is strictly required.
5. Add `catalog/modules/<slug>.toml` (`manifest_version = 2`, explicit `[tiers]`, digest-pinned `image` for production or `build = "modules/<slug>"` for first-party dev).
6. Add the module to `.github/workflows/zos.yml` and `.github/workflows/zos-publish.yml`.

## 4. Adding a device or core SQL migration

- **Device:** Build a standard stdio MCP server with accurate `ToolAnnotations` (`readOnlyHint`), bridge it via `device/` (`zos-device`), and document setup in [`DEVICES.md`](../../DEVICES.md).
- **SQL migration:** Add a sequential, idempotent file under `migrations/` (e.g. `migrations/0012_<topic>.sql`), verify with `zos migrate` and the core test suite, and update [`SCHEMA.md`](../../SCHEMA.md).

## 5. Releases (human or lead only)

Pushing a tag matching `zos-v*` triggers [`.github/workflows/zos-publish.yml`](../../../.github/workflows/zos-publish.yml), which builds and pushes multi-arch (`linux/amd64`, `linux/arm64`) core and module images to GHCR (`ghcr.io/<owner>/zos*:<tag>`) and records their `@sha256:` digests. **Tagging, pushing, and releasing are strictly a human or lead decision** — never push tags or run releases autonomously.

## Safety and privacy rules

- **Fixtures only in tests:** Never read real `chat.db`, AddressBook, Gmail, Calendar, or live LaunchAgents in tests; live smoke checks assert counts and shapes only.
- **Never commit or print secrets** (`.env`, tokens, passphrases, client secrets, real emails, phone numbers, or personal hostnames).
- **Never send real messages or emails** from tests or dev verification without explicit human OK.
- **Never work around macOS TCC** or touch live `~/Library/LaunchAgents` / `launchctl` during development.
