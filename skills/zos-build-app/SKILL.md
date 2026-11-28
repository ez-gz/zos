---
name: zos-build-app
description: Build and iterate on sandboxed personal web apps hosted by the ZOS apps module using apps_write, the injected window.zos.db SDK, and apps_data_* tools. Use when an agent connected to ZOS is asked to create, update, or share data with a ZOS hosted web app.
---

# Building Web Apps with the ZOS `apps` Module

Build interactive HTML/CSS/JS apps published over MCP and opened by the owner under `/admin/m/apps/<name>/`. Full reference: [`modules/apps/README.md`](../../modules/apps/README.md). Complete working checklist example: [`references/checklist-example.json`](references/checklist-example.json).

## 1. File layout and `apps_write` contract

- **`name`:** stable lowercase slug matching `^[a-z0-9][a-z0-9-]{0,62}$`.
- **Entry point:** include `index.html`. Multi-page apps can link to sibling `.html` files with relative `<a href="detail.html">` links (intercepted to load inside the app frame).
- **Relative assets only:** use relative classic `<script defer src="main.js">` and `<link rel="stylesheet" href="styles.css">`, relative `<img src>`, and CSS `url(...)`. The renderer inlines packaged assets into the sandboxed HTML because the iframe has an opaque origin and cannot send session cookies.
- **Bundle imports:** do **not** use ES module relative `import` statements or CSS `@import` — keep scripts classic and self-contained.
- **Allowed extensions & limits:** `html`, `css`, `js`, `json`, `svg`, `png`, `jpg`, `webp`, `ico`, `txt`, `md`, `woff2` (use `"encoding": "base64"` for binary files). Safe relative paths only (no `..` or dotfiles). Caps: 2 MiB/file, 200 files, 10 MiB/app, 32 MiB expanded HTML.
- **Iterate cheaply:** later `apps_write` calls upsert only the changed files in `files` and remove obsolete paths via `delete_paths` — never resend unchanged files unnecessarily.

## 2. Sandbox and CDN limits

The renderer serves every app inside an opaque-origin iframe (`sandbox="allow-scripts allow-forms allow-modals"`) with strict CSP (`modules/apps/src/zos_apps/content.py`):
- **No `fetch` / `XMLHttpRequest` / WebSockets** (`connect-src 'none'`), **no workers** (`worker-src 'none'`), **no nested iframes** (`frame-src 'none'`), **no popups**, **no form POST navigation** (`form-action 'none'`), and **no top-level navigation**.
- **Allowed external script/style CDNs only:** `https://cdnjs.cloudflare.com`, `https://cdn.jsdelivr.net`, `https://unpkg.com`. Prefer zero external dependencies for simple tools; note the app container itself has `egress = false`.
- Use `event.preventDefault()` on `<form>` submit handlers and persist all state through `window.zos.db`.

## 3. Data SDK (`window.zos.db`) and MCP sync (`apps_data_*`)

The renderer injects `window.zos.db` automatically before app scripts run:

```js
await zos.db.put("items", "item-1", { text: "Buy milk", done: false });
await zos.db.put("items", "item-1", { done: true }, { merge: true });
const doc = await zos.db.get("items", "item-1"); // null if missing
const page = await zos.db.query("items", { where: { done: false }, limit: 50, cursor: null });
// page = { documents: [{ id, doc }], cursor, revision }
const stop = await zos.db.subscribe("items", (page) => render(page.documents));
await zos.db.delete("items", "item-1");
```

- **Limits:** each document is a JSON object ≤ 256 KiB after merge; ≤ 10,000 documents per app; collection and document IDs are 1–200 chars without NUL bytes; `query` default limit is 50 (max 100) with exact top-level `where` equality.
- **Live sync with agents:** `subscribe` delivers the first page immediately and polls every 3.5 seconds, firing whenever the app's data revision changes — including writes from MCP tools:
  - `apps_data_get(name, collection, id)` / `apps_data_query(name, collection, where?, limit?, cursor?)` (`read`)
  - `apps_data_put(name, collection, id, doc, merge?)` / `apps_data_delete(name, collection, id)` (`write`)
- Call `stop()` if you ever tear down a subscription.

## 4. Complete example: checklist app

See [`references/checklist-example.json`](references/checklist-example.json) for a complete, validator-tested `apps_write` payload (`name: "checklist"`, `index.html`, `styles.css`, `main.js`) that adds, toggles (`{ merge: true }`), and deletes checklist items in collection `"items"` while staying live-synced with `apps_data_*` via `zos.db.subscribe`.

After calling `apps_write`, return the owner URL from the tool result (`/admin/m/apps/checklist/`). To tweak styling later, call `apps_write` with only `name` and the updated `styles.css`.

## Safety rules

- **Never embed secrets, tokens, passphrases, or `.env` values** inside app source files or `apps_data_*` documents.
- **Avoid untrusted CDN scripts** and remember any external CDN receives resource requests; keep sensitive personal apps self-contained with zero external assets.
- **Never delete an app (`apps_delete`)** without the human's explicit OK.
- **Live checks report counts and shapes only** when inspecting existing apps or documents.
