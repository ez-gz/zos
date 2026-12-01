# Apps for ZOS

Install `apps` from the module catalog. Agents publish HTML, CSS, JavaScript, and an optional `zos-app.json` manifest over MCP. The owner opens the returned URL under `/admin/m/apps/`. The Apps index links to each running app (with its escaped declared actions and collection schemas), its escaped file contents, its collections and documents, and a deletion confirmation.

## Publish and iterate

Call `apps_write` with a stable lowercase app name, an `index.html`, and a `zos-app.json` manifest declaring collection schemas and typed actions. For example:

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
| `apps_describe` | read | Return an app's `zos-app.json` manifest, collection document counts (counts only), and owner URL |
| `apps_write` | write | Create or update metadata, files, and `zos-app.json` atomically |
| `apps_delete` | write, destructive | Delete the app, files and documents |
| `apps_data_get` | read | Read a document, returning null for a missing ID |
| `apps_data_query` | read | Read a collection in ID order, with equality filters and a cursor |
| `apps_data_put` | write | Set or shallow-merge a document (validated against the collection schema when declared) |
| `apps_data_delete` | write, destructive | Delete a document |
| `apps_<app>_<action>` | dynamic (`read` / `write`) | App-declared typed action bound to the app's document store |

## Manifest (`zos-app.json`) and declared actions

Every app SHOULD ship a `zos-app.json` file at the app root so other agents see clear, typed MCP tools instead of guessing collection names and document shapes. Manifests are validated strictly on `apps_write` and rejected atomically if invalid.

- **Top-level fields:** `collections` (object, ≤16 collections) and `actions` (array, ≤32 actions).
- **`collections.<name>`:** `{description?, schema}`:
  - `description`: optional string, ≤300 characters (control characters stripped).
  - `schema`: Draft 2020-12 JSON Schema object with root `"type": "object"` (nesting depth ≤6). Supported keywords: `type`, `properties`, `required`, `additionalProperties`, `enum`, `const`, `minLength`, `maxLength`, `pattern` (≤200 chars), `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `minItems`, `maxItems`, `items`, `anyOf`, `oneOf`, `description`, `title`, `default`. Disallowed: `$ref`, `$defs`, `$dynamicRef`, `patternProperties`, `if`/`then`/`else`, `allOf`, `not`, external refs.
  - When a collection declares a schema, **all writes** — declared action tools, `apps_data_put` (including `merge=true`), and browser `window.zos.db.put` — validate the resulting document against that schema. Collections without a schema keep open JSON object behavior.
- **`actions[]`:** `{name, description, op, collection, input_schema, id?, doc?, defaults?, where?}`:
  - `name`: `^[a-z][a-z0-9_]{0,31}$`. Exposed MCP tool name is `apps_<app_underscored>_<action>` (hyphens in the app slug become `_`), capped at 64 characters. Collisions with built-in `apps_*` tools or another app's actions are rejected on `apps_write`.
  - `description`: required string, ≤300 characters (control characters stripped). Exposed to MCP clients prefixed with `[app: <title>, agent-built] `.
  - `op`: one of `get | query | put | merge | delete` (strictly declarative bindings — no expressions, no server code):
    - `get` / `delete`: `id` names a property in `input_schema.properties`. (`get` sets `readOnlyHint: true`; `delete` sets `destructiveHint: true`.)
    - `query`: optional `where` (list of input field names or `{doc_field: input_field}` map); supports optional `limit` and `cursor` in `input_schema`. Sets `readOnlyHint: true`.
    - `put`: `id` is `"$uuid"` (auto-generated UUID) or an input property name; optional `doc` (field-pick list or `{doc_field: input_field}` rename map; defaults to whole input minus `id`) and static `defaults` object. Returns `{id, doc}`.
    - `merge`: `id` names an input property; shallow-merges mapped `doc` + `defaults` into the existing document and validates the merged document against the collection schema. Returns `{id, doc}`.
- **Live updates & tiers:** adding, changing, or removing `zos-app.json` (or deleting an app with actions) emits `notifications/tools/list_changed`, which ZOS core forwards to connected clients. `catalog/modules/apps.toml` enables `[tiers] dynamic = "hints"`, placing read actions in `read` and write/delete actions in `write` (never `external`), while keeping owner overrides in `/admin/policy` authoritative.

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

Apps remain strictly static HTML/CSS/JS with **no app-supplied server code**; `zos-app.json` actions are declarative bindings onto the standard per-app document store only.

The trusted host verifies the owner proxy signature. It serves owner-rendered and escaped views (including declared actions and collection schemas), verifies CSRF on JSON operations and deletion, and embeds app code in an iframe with an opaque origin. Raw HTML, SVG, other files and raw error responses carry their own sandbox CSP and `nosniff`, including when opened directly. Both sandbox layers allow scripts, forms and modals. Popups and top-level navigation from the iframe are disabled, and the raw CSP blocks form submissions, direct fetches, embedded frames and workers.

The injected SDK opens a message channel with the host. The host checks the sending iframe window, its opaque origin and the page's one-time bootstrap value. The host validates operations (including collection schemas) and sends them to a fixed endpoint for the selected app. Responses travel on the initiating document's port. Navigating away does not hand the successor document that port. Credentials and CSRF tokens stay in the trusted context. The frame can access its own document store. The bridge exposes no ZOS tools, admin operations or selection of another app's store. Agents using MCP have the access their ZOS tool policy grants them.

**Prompt-injection surface (declared tool metadata):** action and collection descriptions in `zos-app.json` are agent-written text that surfaces in other MCP clients' tool lists. To reduce prompt-injection risk and make provenance obvious, descriptions are capped at 300 characters, control characters are stripped, and every declared action tool description is prefixed with `[app: <title>, agent-built] `. Only grant `apps_write` to clients you trust, and review declared actions on the app's owner page or in `/admin/policy`.

**Residual risk:** an app can leak its own documents or user input by navigating its own frame to an external URL. The three permitted script/style CDNs (cdnjs.cloudflare.com, cdn.jsdelivr.net and unpkg.com) also receive resource requests, and code loaded from them executes with the app's access. Enter data only into apps whose publisher and dependencies you trust. Module-container egress is disabled.

## Verification

From this module directory, point `TEST_DATABASE_URL` at a disposable Postgres database. Run `uv sync --frozen`, `uv run playwright install chromium`, `uv run ruff check` and `uv run pytest`. The browser test exercises the production ZOS session-cookie and reverse-proxy code in a local fixture, including schema enforcement and `zos.db.subscribe` receiving an agent's action-tool write. It accepts `CHROMIUM_PATH` or local Chrome on macOS and skips if Chromium is unavailable locally. The CI workflow installs Chromium and requires the test to run. The core suite also installs the catalog module into its disposable host and exercises built-in tools, dynamic actions, dynamic tier assignment, `tools/list_changed`, and owner tier override preservation through the MCP router.
