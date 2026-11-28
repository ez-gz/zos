# Apps for ZOS

Install `apps` from the module catalog. Agents publish HTML, CSS and JavaScript over MCP. The owner opens the returned URL under `/admin/m/apps/`. The Apps index links to each running app, its escaped file contents, its collections and documents, and a deletion confirmation.

## Publish and iterate

Call `apps_write` with a stable lowercase app name and an `index.html`. For example:

```json
{
  "name": "reading",
  "title": "Reading list",
  "files": [
    {"path": "index.html", "content": "<button id='add'>Add book</button><output></output><script defer src='main.js'></script>"},
    {"path": "main.js", "content": "document.querySelector('#add').onclick = async () => { await zos.db.put('books', 'earthsea', {title: 'A Wizard of Earthsea'}); document.querySelector('output').textContent = (await zos.db.get('books', 'earthsea')).title; };"}
  ]
}
```

Open `/admin/m/apps/reading/`. To change the button handler, send just `main.js` in a later write. A write applies metadata edits, file upserts and `delete_paths` together. The app name matches `^[a-z0-9][a-z0-9-]{0,62}$`. Each file path is relative, with non-hidden segments. Supported extensions are html, css, js, json, svg, png, jpg, webp, ico, txt, md and woff2. Binary assets accept `encoding: "base64"`. File sizes are measured after decoding. Each file can contain up to 2 MiB, with at most 200 files and 10 MiB per app.

The renderer injects `window.zos.db` before app scripts. Use relative classic script and stylesheet links, image sources, and CSS image/font URLs for packaged resources. The renderer embeds these assets so the sandbox can use them without the owner's Strict session cookie. Local HTML links open another page of the same app in the frame. Bundle module imports and CSS imports into your published JS and CSS. Stored source remains available in the files view. Expanded HTML asset inclusion has a 32 MiB budget.

| MCP tool | Tier | Operation |
| --- | --- | --- |
| `apps_list` | read | List titles, descriptions, file counts, last updates and owner URLs |
| `apps_get` | read | Read metadata and file listing, or one file via `path`; binary content returns base64 |
| `apps_write` | write | Create or update metadata and files |
| `apps_delete` | write, destructive | Delete the app, files and documents |
| `apps_data_get` | read | Read a document, returning null for a missing ID |
| `apps_data_query` | read | Read a collection in ID order, with equality filters and a cursor |
| `apps_data_put` | write | Set or shallow-merge a document |
| `apps_data_delete` | write, destructive | Delete a document |

## Data SDK

The MCP data tools take `name` to select the app. Browser code receives access to the current app. Each document is a JSON object of at most 256 KiB after merging, with at most 10,000 documents per app across its collections.

```js
await zos.db.put("books", "earthsea", { title: "A Wizard of Earthsea" });
await zos.db.put("books", "earthsea", { finished: true }, { merge: true });
const book = await zos.db.get("books", "earthsea");
const page = await zos.db.query("books", { where: { finished: true }, limit: 25 });
const stop = await zos.db.subscribe("books", page => render(page.documents));
stop();
await zos.db.delete("books", "earthsea");
```

A query returns `{documents: [{id, doc}], cursor, revision}`. Supply the returned cursor to read the next page, until it is null. Each top-level filter value must match exactly, including nested objects and arrays. The default page size is 50 and the maximum is 100. A subscription delivers the first page immediately and polls every 3.5 seconds. Its callback receives a fresh page after the app's data revision changes, including agent writes. The returned function stops polling.

## Threat model

The trusted host verifies the owner proxy signature. It serves owner-rendered and escaped views, verifies CSRF on JSON operations and deletion, and embeds app code in an iframe with an opaque origin. Raw HTML, SVG, other files and raw error responses carry their own sandbox CSP and `nosniff`, including when opened directly. Both sandbox layers allow scripts, forms and modals. Popups and top-level navigation from the iframe are disabled, and the raw CSP blocks form submissions, direct fetches, embedded frames and workers.

The injected SDK opens a message channel with the host. The host checks the sending iframe window, its opaque origin and the page's one-time bootstrap value. The host validates operations and sends them to a fixed endpoint for the selected app. Responses travel on the initiating document's port. Navigating away does not hand the successor document that port. Credentials and CSRF tokens stay in the trusted context. The frame can access its own document store. The bridge exposes no ZOS tools, admin operations or selection of another app's store. Agents using MCP have the access their ZOS tool policy grants them.

**Residual risk:** an app can leak its own documents or user input by navigating its own frame to an external URL. The three permitted script/style CDNs (cdnjs.cloudflare.com, cdn.jsdelivr.net and unpkg.com) also receive resource requests, and code loaded from them executes with the app's access. Enter data only into apps whose publisher and dependencies you trust. Module-container egress is disabled.

## Verification

From this module directory, point `TEST_DATABASE_URL` at a disposable Postgres database. Run `uv sync --frozen`, `uv run playwright install chromium`, `uv run ruff check` and `uv run pytest`. The browser test exercises the production ZOS session-cookie and reverse-proxy code in a local fixture. It accepts `CHROMIUM_PATH` or local Chrome on macOS and skips if Chromium is unavailable locally. The CI workflow installs Chromium and requires the test to run. The core suite also installs the catalog module into its disposable host and exercises the four read and four write tools through the MCP router.
