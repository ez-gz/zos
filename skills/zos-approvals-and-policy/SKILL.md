---
name: zos-approvals-and-policy
description: Configure ZOS tool tiers and per-client policies, handle sync elicitation or async /admin/approvals links when a tool requires approval, or inspect the append-only audit log. Use when adjusting permissions, debugging denied calls, or retrying approval-gated tool calls.
---

# ZOS Approvals, Tiers, and Policy

ZOS enforces a two-layer policy engine server-side before forwarding any tool call. Reference docs: [`PLAN.md`](../../PLAN.md), [`TESTING.md`](../../TESTING.md) § 7, and [`DEVICES.md`](../../DEVICES.md) § 3.

## 1. Tiers vs. per-client decisions

- **Tool tier (global fact about the tool):** `read`, `write`, or `external` (unknown tools default to `external`). Tier sets MCP `ToolAnnotations` and default decisions:
  - `read` → `allow`
  - `write` → `allow`
  - `external` → `require_approval`
- **Decision resolution order** (`src/zos/policy/decisions.py`):
  1. Client-specific rule (longest literal pattern match).
  2. All-clients rule (`client_id IS NULL`, longest literal match).
  3. Tier default (`read`/`write` → `allow`, `external` → `require_approval`).
  4. `trust_ceiling = 'untrusted'` downgrades `require_approval` → `deny` (and hides approval-gated tools).

## 2. Managing policies and tiers

- **Policy overrides** (via `/admin/policy` or CLI):
  ```bash
  zos policy set gmail_send require_approval --client claude-code
  zos policy set "web_*" deny --client untrusted-bot
  zos policy clear gmail_send --client claude-code
  ```
- **Tool tier overrides:** Edit a tool's tier on `/admin/policy`. Owner-edited tiers are never overwritten by catalog manifests, module upgrades, or upstream `tools/list_changed` refreshes.

## 3. Handling `require_approval` during tool calls

- **Clients with MCP elicitation:** ZOS prompts the human inline via `elicitation/create` with the untruncated call arguments.
- **Clients without elicitation (async approval flow):**
  1. ZOS encrypts the arguments in `pending_approvals` (AES-256-GCM) and holds the call up to `ZOS_APPROVAL_WAIT_S` (default 45s). If the human approves within the hold window, the call executes immediately.
  2. If the hold window times out, ZOS returns a tool error containing `https://my-zos.exe.xyz/admin/approvals/<id>`.
  3. **What the agent must do:** surface the exact approval URL to the human, summarize what the call will do, and **wait** for the human to confirm they approved it.
  4. Once the human says it is approved, retry the **exact same tool name and identical arguments** once within the 10-minute TTL. ZOS atomically consumes the approval once and purges the encrypted arguments immediately. Changing any argument changes the SHA-256 `args_digest` and triggers a new approval.

## 4. Audit log

Every tool call, auth failure, policy change, and approval decision is recorded in the append-only `events` table (viewable at `/admin/activity`). Raw tool arguments are **never** stored — only their SHA-256 `args_digest`.

## 5. Judgment rules

- **Never add an `allow` override for shell tools** (`mac_shell_run` or any `*_shell_*`). Shell execution must always stay gated behind explicit owner approval.
- **Keep browser interaction tools gated:** Webpages are untrusted prompt-injection input; never add blanket `allow` overrides for `web_browser_*` external tools.
- **Prefer the narrowest policy:** Scope overrides to one specific tool and one specific client instead of `*` or all-clients. Use `--trust-ceiling untrusted` on headless or experimental clients.
- **Never downgrade a tool's tier merely to grant one client access:** Keep tiers honest (`external` for side effects outside ZOS) and use narrow per-client policy overrides only if the human explicitly asks.
- **An agent must never approve its own request:** Never visit, submit, or automate `/admin/approvals/<id>`, and never ask for the owner passphrase.

## Safety rules

- **Never print or paste** passphrases, tokens, or `.env` values into chat.
- **Never send real messages, emails, or external side effects** without explicit human confirmation.
- **Live audit/policy checks report counts and shapes only** — never surface sensitive payload details.
- **Never work around macOS permissions (TCC)** or ZOS approval gates.
