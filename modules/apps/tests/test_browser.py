import asyncio
import json
import os
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from playwright.async_api import Error, async_playwright, expect

from zos_apps.caller import sign_mcp_caller
from zos_apps.mcp_server import dispatch
from zos_apps.ui import create_ui_app


@asynccontextmanager
async def servers(store):
    with socket.socket() as ui_sock, socket.socket() as proxy_sock:
        for sock in (ui_sock, proxy_sock):
            sock.bind(("127.0.0.1", 0))
            sock.listen()
        ui = uvicorn.Server(
            uvicorn.Config(create_ui_app(store, module_secret="fixture"), log_level="warning")
        )
        ui_task = asyncio.create_task(ui.serve(sockets=[ui_sock]))
        tests = Path(__file__).resolve().parent
        proc = await asyncio.create_subprocess_exec(
            "uv",
            "run",
            "--project",
            str(tests.parents[2]),
            "--frozen",
            "python",
            str(tests / "browser_proxy.py"),
            str(proxy_sock.fileno()),
            str(ui_sock.getsockname()[1]),
            pass_fds=(proxy_sock.fileno(),),
        )
        base = f"http://127.0.0.1:{proxy_sock.getsockname()[1]}"
        try:
            async with httpx.AsyncClient() as c:
                async with asyncio.timeout(20):
                    while proc.returncode is None:
                        if not ui.started:
                            await asyncio.sleep(0.05)
                            continue
                        try:
                            if (await c.get(base + "/login", timeout=0.5)).is_success:
                                break
                        except httpx.HTTPError:
                            await asyncio.sleep(0.05)
            assert proc.returncode is None
            yield base
        finally:
            if proc.returncode is None:
                proc.terminate()
            await proc.wait()
            ui.should_exit = True
            await ui_task


async def test_sandbox_sdk_through_owner_proxy(store):
    async with async_playwright() as pw:
        chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        executable = os.environ.get("CHROMIUM_PATH") or (str(chrome) if chrome.is_file() else None)
        try:
            browser = await pw.chromium.launch(executable_path=executable)
        except Error as exc:
            if os.getenv("APPS_REQUIRE_CHROMIUM") or "doesn't exist" not in str(exc):
                raise
            pytest.skip("Chromium is unavailable")
        try:
            files = [
                {
                    "path": "index.html",
                    "content": '<link rel="stylesheet" href="paint.css"><a href="more.html">Next</a><output></output><script defer src="logic.js"></script>',
                },
                {"path": "paint.css", "content": "output{color:rgb(17, 53, 97)}"},
                {
                    "path": "logic.js",
                    "content": """(async () => {
                      await zos.db.put("notes","one",{label:"Stored"});
                      document.querySelector("output").textContent=(await zos.db.get("notes","one")).label;
                    })();""",
                },
            ]
            files.append(
                {
                    "path": "more.html",
                    "content": """<output></output><script>
                zos.db.get("notes","one").then(doc=>document.querySelector("output").textContent=doc.label);
                </script>""",
                }
            )
            for app in ["alpha", "beta"]:
                await store.write(app, files)
            async with servers(store) as base:
                page = await browser.new_page()
                await page.goto(base + "/login")
                await page.goto(base + "/admin/m/apps/alpha/")
                frame = page.frame_locator("#app-frame")
                await expect(frame.locator("output")).to_have_text("Stored", timeout=15000)
                child = await (await page.locator("#app-frame").element_handle()).content_frame()
                assert (
                    await child.locator("output").evaluate("(e)=>getComputedStyle(e).color")
                    == "rgb(17, 53, 97)"
                )
                assert await child.evaluate("self.origin") == "null"
                assert await child.evaluate(
                    """() => {try {document.cookie; return false} catch {return true}}"""
                )
                assert await child.evaluate(
                    """async () => {try {await fetch('/admin');return false} catch {return true}}"""
                )
                assert await child.evaluate("""async () => {try {await zos.db.put('notes','bad',[]);return false}
                    catch (e) {return e.message === 'Invalid app data request'}}""")
                assert (
                    await store.document("beta", "get", {"collection": "notes", "id": "one"})
                    is None
                )
                await child.evaluate("""async () => { window.stopUpdates=await zos.db.subscribe("notes", page=>{
                    document.querySelector("output").textContent=page.documents[0].doc.label; }); }""")
                await store.document(
                    "alpha",
                    "put",
                    {"collection": "notes", "id": "one", "doc": {"label": "Agent update"}},
                )
                await expect(frame.locator("output")).to_have_text("Agent update", timeout=10000)
                await child.evaluate("window.stopUpdates()")
                await frame.get_by_role("link", name="Next").click()
                await expect(frame.locator("output")).to_have_text("Agent update")
                assert page.url.endswith("/admin/m/apps/alpha/")
                await page.goto(base + "/admin/m/apps/alpha/raw/index.html")
                assert await page.evaluate("self.origin") == "null"
                assert await page.evaluate("""async () => {try {await zos.db.get('notes','one');return false}
                    catch (e) {return e.message.includes('host page')}}""")

                # Shopping-list app with zos-app.json: SDK enforces schema and subscribe sees agent add_item
                shop_manifest = {
                    "collections": {
                        "items": {
                            "description": "Grocery items",
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "minLength": 1},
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
                                "properties": {"name": {"type": "string", "minLength": 1}},
                                "required": ["name"],
                                "additionalProperties": False,
                            },
                        }
                    ],
                }
                await store.write(
                    "shopping-list",
                    [
                        {
                            "path": "index.html",
                            "content": (
                                '<ul id="list"></ul><script>'
                                'zos.db.subscribe("items", page => {'
                                'document.getElementById("list").textContent = '
                                'page.documents.map(d => d.doc.name).join(",");'
                                "});</script>"
                            ),
                        },
                        {"path": "zos-app.json", "content": json.dumps(shop_manifest)},
                    ],
                    title="Shopping List",
                )
                await page.goto(base + "/admin/m/apps/shopping-list/")
                shop_frame = page.frame_locator("#app-frame")
                shop_child = await (await page.locator("#app-frame").element_handle()).content_frame()

                # Browser SDK put violating schema is rejected
                rejected = await shop_child.evaluate(
                    """async () => {try {await zos.db.put('items', 'bad', {wrong: 1}); return false}
                    catch (e) {return e.message.toLowerCase().includes('schema')}}"""
                )
                assert rejected is True

                # Agent invokes declared action tool -> page subscribe sees the new item live!
                action_args = {"name": "Sourdough"}
                meta = sign_mcp_caller(
                    "fixture",
                    principal_id="p",
                    client_id="c",
                    client_name="agent",
                    tool="shopping_list_add_item",
                    args=action_args,
                )
                res = await dispatch(
                    store,
                    "fixture",
                    SimpleNamespace(
                        name="shopping_list_add_item",
                        arguments=action_args,
                        meta={"zos/caller": meta},
                    ),
                )
                assert not res.is_error, res.content
                await expect(shop_frame.locator("#list")).to_have_text("Sourdough", timeout=10000)
        finally:
            await browser.close()
