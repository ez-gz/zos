# ZOS v3.3.2

**Apps are agent-built modules.** This covers changes since `zos-v3.3.1`.

## Apps 0.2.0

- **`zos-app.json` manifest:** an app declares `collections`, with a JSON Schema for each document, and declarative `actions` (`get | query | put | merge | delete` on a collection). No app-supplied server code, ever.
- **Each action is an MCP tool** named `apps_<app>_<action>`, e.g. `apps_shopping_add_item`.
  - Read actions land in the read tier and everything else in the write tier.
  - Clients receive `tools/list_changed` when an app's actions change.
  - Descriptions are capped and labelled `[app: <title>, agent-built]`.
- **Schemas are enforced everywhere:** action tools, `apps_data_*`, and the page SDK (`zos.db.put/merge`) all validate against the collection schema. What an agent writes is exactly what the UI reads.
- **`apps_describe(name)`** returns an app's manifest, collection counts and owner URL.
- The owner UI shows each app's actions and schemas.
- Apps without a manifest keep working; they just expose no action tools.

## Core

- A catalog `[tiers] dynamic = "hints"` option (only the apps module uses it): a module's runtime-added tools take `read` from `readOnlyHint`, otherwise `write`. Never `external`. Owner tier overrides always win, and pruning only removes tiers core created from hints.

## Upgrade

```bash
sudo bash /opt/zos/zos/deploy/install.sh --update --ref zos-v3.3.2
```

To give an existing app named tools, ask your agent to add a `zos-app.json` (see the `zos-build-app` skill and `references/shopping-list-example.json`).
