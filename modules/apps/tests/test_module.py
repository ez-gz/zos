import asyncio
import base64
import json
import tomllib
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from zos_apps import model
from zos_apps.caller import sign_mcp_caller
from zos_apps.content import RAW_CSP, render_html
from zos_apps.mcp_server import TOOLS, dispatch
from zos_apps.ui import create_ui_app


@pytest.mark.parametrize("name", ["", "x" * 64, ".abc", "A", "a/b", "-x", "a\n"])
def test_invalid_slug(name):
    with pytest.raises(ValueError):
        model.slug(name)


@pytest.mark.parametrize(
    "path",
    [
        "../x.js",
        "/x.html",
        "a/../x.css",
        ".x.js",
        "a/.x.js",
        "x.exe",
        "a//x.md",
        "a\\b.txt",
        "%2e%2e/x.svg",
        "./x.js",
        "",
        "é/..",
    ],
)
def test_invalid_path(path):
    with pytest.raises(ValueError):
        model.file_type(path)


def test_mime_allowlist_and_binary():
    assert set(model.MIME) == set(
        [
            ".html",
            ".css",
            ".js",
            ".json",
            ".svg",
            ".png",
            ".jpg",
            ".webp",
            ".ico",
            ".txt",
            ".md",
            ".woff2",
        ]
    )
    for ext, mime in model.MIME.items():
        assert model.file_type("nested/asset" + ext) == mime
    assert (
        model.decode_file({"path": "icon.png", "content": "//8=", "encoding": "base64"})[2]
        == b"\xff\xff"
    )
    with pytest.raises(ValueError):
        model.decode_file({"path": "index.html", "content": "//8=", "encoding": "base64"})


def test_manifest_tiers_exactly_match_hints():
    manifest = tomllib.loads(
        (Path(__file__).resolve().parents[3] / "catalog/modules/apps.toml").read_text()
    )
    tiers = manifest["tiers"]
    assert tiers == {
        "default": "write",
        "dynamic": "hints",
        **dict.fromkeys(
            ["apps_list", "apps_get", "apps_describe", "apps_data_get", "apps_data_query"],
            "read",
        ),
    }
    assert len(TOOLS) == 9
    for tool in TOOLS:
        tier = tiers.get("apps_" + tool.name, tiers["default"])
        assert tool.annotations.read_only_hint == (tier == "read")
        assert tool.annotations.destructive_hint == (tool.name in {"delete", "data_delete"})
        assert tool.annotations.open_world_hint is False


async def test_atomic_file_updates_and_limits(store):
    await store.init_schema()
    limit = "x" * model.FILE_BYTES
    at_limit = [{"path": f"{i}.txt", "content": limit} for i in range(5)]
    name = "a"
    await store.write(name, at_limit, title="First")
    with pytest.raises(ValueError, match="10 MiB"):
        await store.write(name, [{"path": "extra.txt", "content": "!"}], title="Second")
    with pytest.raises(ValueError, match="2 MiB"):
        await store.write(name, [{"path": "large.txt", "content": limit + "!"}])
    assert (await store.list())[0]["title"] == "First"
    await store.write(name, [{"path": "new.txt", "content": "new"}], delete_paths=["1.txt"])
    await store.write(name, [{"path": "new.txt", "content": "changed"}])
    assert (await store.get(name, "new.txt"))["content"] == "changed"
    assert len((await store.get(name))["files"]) == 5
    await store.write("many", [{"path": f"{i}.txt", "content": ""} for i in range(200)])
    with pytest.raises(ValueError, match="200 files"):
        await store.write("many", [{"path": "extra.txt", "content": ""}])


async def test_doc_limits_and_concurrent_puts(store):
    await store.write("app")

    async def put(ident, doc, merge=False):
        return await store.document(
            "app", "put", {"collection": "rows", "id": ident, "doc": doc, "merge": merge}
        )

    await put("row", {"a": "x" * (model.DOC_BYTES - 10)})
    with pytest.raises(ValueError, match="256 KiB"):
        await put("row", {"b": "xx"}, True)
    assert "b" not in await store.document("app", "get", {"collection": "rows", "id": "row"})
    assert model.APP_DOCS == 10_000
    async with store.pool.connection() as conn:
        await conn.execute("""INSERT INTO documents(app,collection,id,doc)
            SELECT 'app','other', n::text, '{}'::jsonb FROM generate_series(1,9998) n""")
    results = await asyncio.gather(put("b", {}), put("c", {}), return_exceptions=True)
    assert sum(isinstance(r, ValueError) for r in results) == 1
    await put("row", {})
    await asyncio.gather(put("row", {"n": 1}, True), put("row", {"m": 2}, True))
    assert await store.document("app", "get", {"collection": "rows", "id": "row"}) == {
        "n": 1,
        "m": 2,
    }


async def test_mcp_round_trip_cursor_equality_and_scoping(store):
    async def call(tool, **args):
        meta = sign_mcp_caller(
            "fixture", principal_id="p", client_id="c", client_name="builder", tool=tool, args=args
        )
        result = await dispatch(
            store, "fixture", SimpleNamespace(name=tool, arguments=args, meta={"zos/caller": meta})
        )
        assert not result.is_error, result.content
        return json.loads(result.content[0].text)

    for name in ("alpha", "beta"):
        w = await call(
            "write", name=name, files=[{"path": "index.html", "content": "<p>Hello</p>"}]
        )
        assert w["url"] == f"/admin/m/apps/{name}/"
    assert len(await call("list")) == 2
    assert (await call("get", name="alpha", path="index.html"))["content"] == "<p>Hello</p>"
    for ident in ["1", "2", "3"]:
        await call(
            "data_put", name="alpha", collection="t", id=ident, doc={"kind": {"a": 1}, "flag": None}
        )
    await call("data_put", name="alpha", collection="t", id="3", doc={"kind": {"a": 1, "b": 2}})
    args = {
        "name": "alpha",
        "collection": "t",
        "where": {"flag": None, "kind": {"a": 1}},
        "limit": 1,
    }
    found = await call("data_query", **args)
    assert found["documents"][0]["id"] == "1" and found["cursor"] == "1"
    last = await call("data_query", **args, cursor=found["cursor"])
    assert last["documents"][0]["id"] == "2" and last["cursor"] is None
    await call("data_put", name="alpha", collection="t", id="1", doc={"ok": True}, merge=True)
    assert (await call("data_get", name="alpha", collection="t", id="1"))["kind"] == {"a": 1}
    assert await call("data_get", name="beta", collection="t", id="1") is None
    await call("data_delete", name="alpha", collection="t", id="1")
    await call("delete", name="alpha")
    await call("write", name="alpha", files=[])
    assert (await call("data_query", name="alpha", collection="t"))["documents"] == []


def test_packaged_css_font_and_image():
    assets = {
        "index.html": b'<link rel="stylesheet" href="style/app.css"><img src="img.png">',
        "style/app.css": b'@font-face{src:url("../font.woff2")} body{background:url(../img.png)}',
        "img.png": b"image",
        "font.woff2": b"font",
    }
    html = render_html("index.html", assets)
    assert html.count("data:image/png;base64," + base64.b64encode(b"image").decode()) == 2
    assert "data:font/woff2;base64," in html


async def test_owner_ui_raw_headers_and_scoped_json_api(store, owner_headers):
    await store.write(
        "raw",
        [
            {"path": "index.html", "content": "<h1>source</h1>"},
            {"path": "pic.svg", "content": "<svg/>"},
        ],
        title="<raw>",
    )
    await store.write("other")
    ui = create_ui_app(store, module_secret="fixture")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=ui), base_url="http://test"
    ) as c:
        denied = await c.get("/raw/raw/index.html")
        assert denied.status_code == 403 and denied.headers["content-security-policy"] == RAW_CSP
        c.headers.update(owner_headers)
        for path, status in [
            ("index.html", 200),
            ("pic.svg", 200),
            ("missing.html", 404),
            ("bad.exe", 400),
        ]:
            raw = await c.get("/raw/raw/" + path)
            assert raw.status_code == status
            assert (
                raw.headers["content-security-policy"] == RAW_CSP and "allow-popups" not in RAW_CSP
            )
            assert "allow-same-origin" not in RAW_CSP and "connect-src 'none'" in RAW_CSP
            assert raw.headers["x-content-type-options"] == "nosniff"
        assert (await c.get("/raw/raw/pic.svg")).headers["content-type"].startswith("image/svg+xml")
        host = await c.get("/raw/")
        assert (
            "sandbox=" in host.text
            and "frame-ancestors 'none'" in host.headers["content-security-policy"]
        )
        assert "&lt;h1&gt;" in (await c.get("/raw/files/?path=index.html")).text
        body = {"method": "put", "args": {"collection": "t", "id": "1", "doc": {"value": "<em>"}}}
        assert (await c.post("/raw/_db", json=body)).status_code == 403
        c.headers["X-CSRF-Token"] = c.cookies["apps_csrf"]
        assert (await c.post("/raw/_db", json=body)).json() == {"value": "<em>"}
        assert "&lt;em&gt;" in (await c.get("/raw/data/?collection=t")).text
        body["args"]["name"] = "other"
        assert (await c.post("/raw/_db", json=body)).status_code == 400
        assert await store.document("other", "get", {"collection": "t", "id": "1"}) is None
        assert (await c.post("/raw/delete")).status_code == 403
        assert (
            await c.post("/raw/delete", data={"csrf": c.cookies["apps_csrf"]})
        ).status_code == 303


SHOPPING_MANIFEST = {
    "collections": {
        "items": {
            "description": "Grocery items",
            "schema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": 1},
                    "qty": {"type": "string"},
                    "checked": {"type": "boolean"},
                },
                "required": ["name", "checked"],
                "additionalProperties": False,
            },
        }
    },
    "actions": [
        {
            "name": "add_item",
            "description": "Add a grocery item",
            "op": "put",
            "collection": "items",
            "id": "$uuid",
            "defaults": {"checked": False},
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": 1},
                    "qty": {"type": "string"},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_items",
            "description": "List grocery items",
            "op": "query",
            "collection": "items",
            "where": ["checked"],
            "input_schema": {
                "type": "object",
                "properties": {
                    "checked": {"type": "boolean"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "cursor": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "get_item",
            "description": "Get one grocery item",
            "op": "get",
            "collection": "items",
            "id": "id",
            "input_schema": {
                "type": "object",
                "properties": {"id": {"type": "string", "minLength": 1}},
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "check_item",
            "description": "Mark an item checked or unchecked",
            "op": "merge",
            "collection": "items",
            "id": "id",
            "doc": ["checked"],
            "input_schema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "checked": {"type": "boolean"},
                },
                "required": ["id", "checked"],
                "additionalProperties": False,
            },
        },
        {
            "name": "remove_item",
            "description": "Remove a grocery item",
            "op": "delete",
            "collection": "items",
            "id": "id",
            "input_schema": {
                "type": "object",
                "properties": {"id": {"type": "string", "minLength": 1}},
                "required": ["id"],
                "additionalProperties": False,
            },
        },
    ],
}


def test_manifest_validation_limits_sanitization_and_naming():
    from zos_apps import manifest

    parsed = manifest.parse_manifest(json.dumps(SHOPPING_MANIFEST), app_slug="shopping-list")
    assert len(parsed["actions"]) == 5
    assert parsed["actions"][0]["local_name"] == "shopping_list_add_item"

    # Control chars stripped & provenance prefixed
    desc = manifest.format_action_description("Shop\n\x00List\t!", "shop", "Add\r\nitem\x07")
    assert desc == "[app: Shop List !, agent-built] Add item"

    # Description > 300 chars rejected
    too_long = json.loads(json.dumps(SHOPPING_MANIFEST))
    too_long["actions"][0]["description"] = "x" * 301
    with pytest.raises(ValueError, match="300"):
        manifest.parse_manifest(json.dumps(too_long), app_slug="shop")

    too_long_col = json.loads(json.dumps(SHOPPING_MANIFEST))
    too_long_col["collections"]["items"]["description"] = "y" * 301
    with pytest.raises(ValueError, match="300"):
        manifest.parse_manifest(json.dumps(too_long_col), app_slug="shop")

    # Disallowed JSON Schema keywords ($ref, $defs, patternProperties) rejected
    bad_ref = json.loads(json.dumps(SHOPPING_MANIFEST))
    bad_ref["collections"]["items"]["schema"]["$defs"] = {}
    with pytest.raises(ValueError, match="unsupported JSON Schema"):
        manifest.parse_manifest(json.dumps(bad_ref), app_slug="shop")

    # Root must be type='object'
    bad_root = {"collections": {"c": {"schema": {"type": "array"}}}}
    with pytest.raises(ValueError, match="type='object'"):
        manifest.parse_manifest(json.dumps(bad_root), app_slug="shop")

    # Limits: >16 collections and >32 actions rejected
    many_cols = {
        "collections": {f"c{i}": {"schema": {"type": "object"}} for i in range(17)},
    }
    with pytest.raises(ValueError, match="16"):
        manifest.parse_manifest(json.dumps(many_cols), app_slug="shop")

    many_acts = {
        "actions": [
            {
                "name": f"act_{i}",
                "description": "Action",
                "op": "query",
                "collection": "items",
                "input_schema": {"type": "object"},
            }
            for i in range(33)
        ]
    }
    with pytest.raises(ValueError, match="32"):
        manifest.parse_manifest(json.dumps(many_acts), app_slug="shop")

    # Tool name > 64 chars rejected (`apps_` + 60 chars = 65)
    with pytest.raises(ValueError, match="64"):
        manifest.local_tool_name("a" * 50, "b" * 10)

    # Collision with built-in tool (`apps_data_get`) rejected
    with pytest.raises(ValueError, match="built-in"):
        manifest.local_tool_name("data", "get")


async def test_actions_round_trip_collisions_schema_enforcement_describe_and_ui(store, owner_headers):
    events = []

    async def on_changed():
        events.append(1)

    store.add_tools_changed_listener(on_changed)

    async def call(tool, **args):
        meta = sign_mcp_caller(
            "fixture", principal_id="p", client_id="c", client_name="agent", tool=tool, args=args
        )
        return await dispatch(
            store, "fixture", SimpleNamespace(name=tool, arguments=args, meta={"zos/caller": meta})
        )

    # 1. Invalid manifest rejected atomically on apps_write (app not created)
    bad = await call(
        "write",
        name="broken",
        files=[{"path": "zos-app.json", "content": '{"unknown_key": 1}'}],
    )
    assert bad.is_error
    assert await store.list() == []

    # 2. Valid manifest writes cleanly and fires tools_changed
    ok = await call(
        "write",
        name="shopping-list",
        title="Shopping <List>",
        files=[
            {"path": "index.html", "content": "<h1>Shop</h1>"},
            {"path": "zos-app.json", "content": json.dumps(SHOPPING_MANIFEST)},
        ],
    )
    assert not ok.is_error, ok.content
    assert len(events) == 1

    # 3. Dynamic tools list has provenance prefix and accurate read/destructive hints
    action_tools = await store.list_action_tools()
    by_name = {t.name: t for t in action_tools}
    assert set(by_name) == {
        "shopping_list_add_item",
        "shopping_list_list_items",
        "shopping_list_get_item",
        "shopping_list_check_item",
        "shopping_list_remove_item",
    }
    assert by_name["shopping_list_add_item"].description == (
        "[app: Shopping <List>, agent-built] Add a grocery item"
    )
    assert by_name["shopping_list_list_items"].annotations.read_only_hint is True
    assert by_name["shopping_list_get_item"].annotations.read_only_hint is True
    assert by_name["shopping_list_add_item"].annotations.read_only_hint is False
    assert by_name["shopping_list_check_item"].annotations.read_only_hint is False
    assert by_name["shopping_list_remove_item"].annotations.destructive_hint is True

    # 4. Cross-app tool name collision rejected (app 'shopping' action 'list_add_item')
    collision = await call(
        "write",
        name="shopping",
        files=[
            {
                "path": "zos-app.json",
                "content": json.dumps(
                    {
                        "actions": [
                            {
                                "name": "list_add_item",
                                "description": "Collides",
                                "op": "query",
                                "collection": "x",
                                "input_schema": {"type": "object"},
                            }
                        ]
                    }
                ),
            }
        ],
    )
    assert collision.is_error
    assert "collision" in collision.content[0].text.lower()

    # 5. Execute action tools: add_item ($uuid + defaults), list_items, get_item, check_item, remove_item
    added = await call("shopping_list_add_item", name="Oat milk", qty="2")
    assert not added.is_error, added.content
    added_data = json.loads(added.content[0].text)
    item_id = added_data["id"]
    assert added_data["doc"] == {"name": "Oat milk", "qty": "2", "checked": False}

    # Invalid input args rejected against input_schema
    bad_in = await call("shopping_list_add_item", name="")
    assert bad_in.is_error

    listed = json.loads((await call("shopping_list_list_items", checked=False)).content[0].text)
    assert len(listed["documents"]) == 1 and listed["documents"][0]["id"] == item_id

    fetched = json.loads((await call("shopping_list_get_item", id=item_id)).content[0].text)
    assert fetched["name"] == "Oat milk"

    checked = json.loads(
        (await call("shopping_list_check_item", id=item_id, checked=True)).content[0].text
    )
    assert checked["doc"] == {"name": "Oat milk", "qty": "2", "checked": True}

    # 6. Schema enforcement through apps_data_put AND browser SDK /_db API (while undeclared collections stay open)
    bad_data_put = await call(
        "data_put",
        name="shopping-list",
        collection="items",
        id="bad-1",
        doc={"name": "Bread"},  # missing required 'checked'
    )
    assert bad_data_put.is_error and "schema" in bad_data_put.content[0].text.lower()

    bad_merge = await call(
        "data_put",
        name="shopping-list",
        collection="items",
        id=item_id,
        doc={"extra_field": 123},  # violates additionalProperties: false
        merge=True,
    )
    assert bad_merge.is_error and "schema" in bad_merge.content[0].text.lower()

    # Undeclared collection keeps existing behavior
    open_col = await call(
        "data_put", name="shopping-list", collection="scratch", id="1", doc={"anything": [1, 2]}
    )
    assert not open_col.is_error

    # 7. apps_describe returns manifest, counts only (no doc contents), and owner URL
    desc_res = json.loads((await call("describe", name="shopping-list")).content[0].text)
    assert desc_res["url"] == "/admin/m/apps/shopping-list/"
    assert desc_res["manifest"] is not None
    assert len(desc_res["manifest"]["actions"]) == 5
    assert "Oat milk" not in json.dumps(desc_res)
    col_map = {c["collection"]: c for c in desc_res["collections"]}
    assert col_map["items"]["count"] == 1 and col_map["items"]["has_schema"] is True
    assert col_map["scratch"]["count"] == 1 and col_map["scratch"]["has_schema"] is False

    # 8. Owner UI renders escaped actions & collection schemas + rejects invalid SDK /_db write;
    # app with no manifest renders "No actions declared"
    await call("write", name="plain", files=[{"path": "index.html", "content": "<p>Plain</p>"}])
    ui = create_ui_app(store, module_secret="fixture")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=ui), base_url="http://test", headers=owner_headers
    ) as c:
        shop_page = await c.get("/shopping-list/")
        assert shop_page.status_code == 200
        assert "apps_shopping_list_add_item" in shop_page.text
        assert "Grocery items" in shop_page.text
        assert "Shopping &lt;List&gt;" in shop_page.text

        plain_page = await c.get("/plain/")
        assert plain_page.status_code == 200
        assert "No actions declared" in plain_page.text

        c.headers["X-CSRF-Token"] = c.cookies["apps_csrf"]
        sdk_bad = await c.post(
            "/shopping-list/_db",
            json={"method": "put", "args": {"collection": "items", "id": "x", "doc": {"bad": 1}}},
        )
        assert sdk_bad.status_code == 400 and "schema" in sdk_bad.json()["error"].lower()

    # 9. Remove item and delete app -> tools_changed fires again
    removed = json.loads((await call("shopping_list_remove_item", id=item_id)).content[0].text)
    assert removed == {"deleted": True}

    prev_events = len(events)
    await call("delete", name="shopping-list")
    assert len(events) == prev_events + 1
    assert await store.list_action_tools() == []
