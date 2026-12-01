---
name: zos-build-app
description: Build and iterate on sandboxed personal web apps hosted by the ZOS apps module using apps_write, zos-app.json declared actions and schemas, the window.zos.db SDK, and apps_describe. Use when creating, updating, or interacting with a ZOS hosted web app.
---

# Building Web Apps with the ZOS `apps` Module

Build interactive HTML/CSS/JS apps published over MCP and opened by the owner under `/admin/m/apps/<name>/`. Full reference: [`modules/apps/README.md`](../../modules/apps/README.md). Working examples: [`references/shopping-list-example.json`](references/shopping-list-example.json) and [`references/checklist-example.json`](references/checklist-example.json).

## 1. File layout and `zos-app.json` manifest

- **`name`:** stable lowercase slug matching `^[a-z0-9][a-z0-9-]{0,62}$`.
- **Entry point:** include `index.html`. Multi-page apps can link to sibling `.html` files with relative `<a href="detail.html">` links (intercepted to load inside the app frame).
- **Ship `zos-app.json` (SHOULD):** every app with data SHOULD include a `zos-app.json` manifest at the app root declaring `collections` (JSON Schema Draft 2020-12 subset, ≤16) and `actions` (≤32). Each declared action becomes a typed MCP tool `apps_<app_underscored>_<action>` (≤64 chars) with validated inputs and schema-enforced writes, so any agent can operate the app like a first-party module without guessing collection names or shapes.
  - Supported ops: `get`, `query` (`read` tier), `put`, `merge`, `delete` (`write` tier; `delete` is destructive). No server code or expressions.
  - Keep action and collection descriptions clear, concise (≤300 chars, no control chars); ZOS prefixes tool descriptions with `[app: <title>, agent-built] `.
  - When interacting with an existing app, call `apps_describe(name)` first and **use the app's declared action tools** instead of raw `apps_data_*` whenever actions exist.
- **Relative assets only:** use relative classic `<script defer src="main.js">`, `<link rel="stylesheet" href="styles.css">`, relative `<img src>`, and CSS `url(...)`. Do **not** use ES module relative `import` statements or CSS `@import`.
- **Allowed extensions & limits:** `html`, `css`, `js`, `json`, `svg`, `png`, `jpg`, `webp`, `ico`, `txt`, `md`, `woff2` (`"encoding": "base64"` for binary). Safe relative paths only (no `..` or dotfiles). Caps: 2 MiB/file, 200 files, 10 MiB/app, 32 MiB expanded HTML.
- **Iterate cheaply:** later `apps_write` calls upsert only changed files in `files` and remove obsolete paths via `delete_paths`.

## 2. Sandbox and CDN limits

Every app runs inside an opaque-origin iframe (`sandbox="allow-scripts allow-forms allow-modals"`) with strict CSP (`modules/apps/src/zos_apps/content.py`):
- **No `fetch` / `XMLHttpRequest` / WebSockets** (`connect-src 'none'`), **no workers**, **no nested iframes**, **no popups**, **no form POST navigation**, and **no top-level navigation**.
- **Allowed external script/style CDNs only:** `https://cdnjs.cloudflare.com`, `https://cdn.jsdelivr.net`, `https://unpkg.com`. Prefer zero external dependencies; the app container has `egress = false`.
- Use `event.preventDefault()` on `<form>` submit handlers and persist all state through `window.zos.db`.

## 3. Data SDK (`window.zos.db`) and live sync

The renderer injects `window.zos.db` automatically before app scripts run:

```js
await zos.db.put("items", "item-1", { name: "Oat milk", checked: false });
await zos.db.put("items", "item-1", { checked: true }, { merge: true });
const doc = await zos.db.get("items", "item-1"); // null if missing
const page = await zos.db.query("items", { where: { checked: false }, limit: 50, cursor: null });
const stop = await zos.db.subscribe("items", (page) => render(page.documents));
await zos.db.delete("items", "item-1");
```

- **Schema enforcement everywhere:** when `zos-app.json` declares a schema for a collection, `zos.db.put` (including `merge: true`), declared action tools, and `apps_data_put` all enforce it.
- **Limits:** JSON objects ≤256 KiB after merge; ≤10,000 docs/app; collection/doc IDs 1–200 chars; `query` default limit 50 (max 100) with exact top-level `where` equality.
- **Live sync:** `subscribe` delivers the first page immediately and polls every 3.5s whenever the revision changes — including agent writes via declared action tools (`apps_<app>_<action>`) or `apps_data_*`. Call `stop()` on teardown.

## 4. Examples

- **Shopping list (recommended starter):** [`references/shopping-list-example.json`](references/shopping-list-example.json) — full `apps_write` payload (`name: "shopping-list"`) with `zos-app.json` declaring `add_item`, `list_items`, `check_item`, and `remove_item`, synced live with the browser UI.
- **Checklist:** [`references/checklist-example.json`](references/checklist-example.json) — full `apps_write` payload (`name: "checklist"`) with `zos-app.json` declaring `add_item`, `list_items`, `toggle_item`, and `remove_item`.

After calling `apps_write`, return the owner URL from the tool result (e.g. `/admin/m/apps/shopping-list/`).

## Safety rules

- **Never embed secrets, tokens, passphrases, or `.env` values** inside app files, manifests, or documents.
- **Avoid untrusted CDN scripts**; keep sensitive personal apps self-contained with zero external assets.
- **Never delete an app (`apps_delete`)** without the human's explicit OK.
- **Live checks report counts and shapes only** (prefer `apps_describe(name)` over dumping documents).
