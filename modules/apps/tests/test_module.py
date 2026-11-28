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
        **dict.fromkeys(["apps_list", "apps_get", "apps_data_get", "apps_data_query"], "read"),
    }
    assert len(TOOLS) == 8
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
