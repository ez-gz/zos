"""Tests for ZGD1 Google Drive service (`gdrive`) in `modules/google`."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import zipfile
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

import httpx
import mcp_types as types
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from test_google_module import SECRET, _free_port, _temp_store
from zos_google.caller import (
    HTTP_CALLER_HEADER,
    HTTP_CALLER_SIGNATURE_HEADER,
    MCP_CALLER_META_KEY,
    sign_http_caller,
    sign_mcp_caller,
)
from zos_google.drive import (
    MAX_READ_BYTES,
    MAX_READ_CHARS,
    MAX_UPLOAD_BYTES,
    GoogleDriveService,
)
from zos_google.mcp_server import create_mcp_app
from zos_google.oauth import SERVICE_SCOPES, GoogleClient
from zos_google.ui import create_ui_app


def _make_minimal_pdf(text: str) -> bytes:
    """Create a valid minimal single-page PDF containing `text` (parseable by pypdf)."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET\n".encode("latin-1")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"endstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def _make_minimal_xlsx(sheets: dict[str, list[list[str]]]) -> bytes:
    """Create a minimal valid .xlsx ZIP with named sheets and shared strings."""
    shared: list[str] = []
    shared_idx: dict[str, int] = {}

    def _sidx(val: str) -> int:
        if val not in shared_idx:
            shared_idx[val] = len(shared)
            shared.append(val)
        return shared_idx[val]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        wb_sheets: list[str] = []
        rels: list[str] = []
        for idx, (sheet_name, rows) in enumerate(sheets.items(), start=1):
            rid = f"rId{idx}"
            wb_sheets.append(f'<sheet name="{sheet_name}" sheetId="{idx}" r:id="{rid}"/>')
            rels.append(
                f'<Relationship Id="{rid}" '
                f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{idx}.xml"/>'
            )
            row_xml: list[str] = []
            for r_i, row in enumerate(rows, start=1):
                cells: list[str] = []
                for c_i, val in enumerate(row):
                    col = chr(ord("A") + c_i)
                    si = _sidx(val)
                    cells.append(f'<c r="{col}{r_i}" t="s"><v>{si}</v></c>')
                row_xml.append(f'<row r="{r_i}">{"".join(cells)}</row>')
            ws_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml)}</sheetData>'
                "</worksheet>"
            )
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", ws_xml)

        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets)}</sheets>'
            "</workbook>"
        )
        rels_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(rels)}'
            "</Relationships>"
        )
        ss_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + "".join(f"<si><t>{s}</t></si>" for s in shared)
            + "</sst>"
        )
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/sharedStrings.xml", ss_xml)
    return buf.getvalue()


async def test_gdrive_scopes_and_tools_annotations() -> None:
    """gdrive uses drive.readonly + drive.file (never full drive) and exposes exact 4 tools."""
    scopes = set(SERVICE_SCOPES["gdrive"])
    assert scopes == {
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/drive.file",
    }
    assert "https://www.googleapis.com/auth/drive" not in scopes

    async with _temp_store("gdrive") as store:
        gclient = GoogleClient(store, service="gdrive", client_id="cid", client_secret="csec")
        svc = GoogleDriveService(gclient)
        tools = {t.name: t for t in await svc.list_tools()}
        assert set(tools) == {"search", "list", "read", "upload"}
        assert tools["search"].annotations and tools["search"].annotations.read_only_hint is True
        assert tools["list"].annotations and tools["list"].annotations.read_only_hint is True
        assert tools["read"].annotations and tools["read"].annotations.read_only_hint is True
        assert tools["upload"].annotations and tools["upload"].annotations.read_only_hint is False


async def test_gdrive_search_and_list_pagination() -> None:
    """search and list pass proper Drive queries, return required fields, and support pagination."""
    seen_queries: list[dict[str, str]] = []

    def fake_drive(request: httpx.Request) -> httpx.Response:
        qs = {k: v[0] for k, v in parse_qs(urlparse(str(request.url)).query).items()}
        seen_queries.append(qs)
        if qs.get("pageToken") == "tok-page-2":
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "f2",
                            "name": "Page 2 Notes",
                            "mimeType": "text/plain",
                            "modifiedTime": "2026-12-20T00:00:00Z",
                            "webViewLink": "https://drive.google.com/file/d/f2/view",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "nextPageToken": "tok-page-2",
                "files": [
                    {
                        "id": "f1",
                        "name": "Q4 Plan",
                        "mimeType": "application/vnd.google-apps.document",
                        "modifiedTime": "2026-12-21T10:00:00Z",
                        "webViewLink": "https://docs.google.com/document/d/f1/edit",
                    }
                ],
            },
        )

    transport = httpx.MockTransport(fake_drive)
    async with _temp_store("gdrive") as store:
        await store.save_tokens(
            account="owner@example.com",
            scopes=list(SERVICE_SCOPES["gdrive"]),
            access_token="at-drive",
            refresh_token="rt-drive",
            expires_in=3600,
        )
        gclient = GoogleClient(
            store,
            service="gdrive",
            client_id="cid",
            client_secret="csec",
            http_client_factory=lambda: httpx.AsyncClient(transport=transport),
        )
        svc = GoogleDriveService(gclient)

        # Search page 1 (with single quote escaping check)
        r1 = await svc.call_tool("search", {"query": "Q4 'Plan'"})
        assert not r1.is_error, r1.content[0].text
        d1 = json.loads(r1.content[0].text)
        assert d1["count"] == 1
        assert d1["next_page_token"] == "tok-page-2"
        f1 = d1["files"][0]
        assert set(f1) >= {"id", "name", "mimeType", "modifiedTime", "webViewLink"}
        assert "trashed = false" in seen_queries[0]["q"]
        assert "name contains" in seen_queries[0]["q"] and "fullText contains" in seen_queries[0]["q"]
        assert r"Q4 \'Plan\'" in seen_queries[0]["q"]

        # Search page 2
        r2 = await svc.call_tool("search", {"query": "Q4", "limit": 5, "page_token": "tok-page-2"})
        assert not r2.is_error
        d2 = json.loads(r2.content[0].text)
        assert d2["count"] == 1 and d2["files"][0]["id"] == "f2"
        assert d2["next_page_token"] is None
        assert seen_queries[1]["pageSize"] == "5"
        assert seen_queries[1]["pageToken"] == "tok-page-2"

        # List default root folder
        r_root = await svc.call_tool("list", {})
        assert not r_root.is_error
        assert seen_queries[2]["q"] == "'root' in parents and trashed = false"

        # List specific folder
        r_sub = await svc.call_tool("list", {"folder_id": "folder-abc", "limit": 10})
        assert not r_sub.is_error
        assert seen_queries[3]["q"] == "'folder-abc' in parents and trashed = false"
        assert seen_queries[3]["pageSize"] == "10"


async def test_gdrive_read_all_types_caps_truncation_and_unsupported() -> None:
    """gdrive_read handles Docs, Sheets (first + named), Slides, PDF, text, caps/truncation, and unsupported types."""
    pdf_bytes = _make_minimal_pdf("Hello from Drive PDF")
    xlsx_bytes = _make_minimal_xlsx(
        {
            "Overview": [["Metric", "Value"], ["Users", "42"]],
            "Q4 Budget": [["Item", "Cost"], ["Servers", "120"], ["Coffee", "55"]],
        }
    )
    huge_text = ("A" * (MAX_READ_CHARS + 500)).encode("utf-8")

    files_meta: dict[str, dict[str, Any]] = {
        "doc-1": {
            "id": "doc-1",
            "name": "Design Doc",
            "mimeType": "application/vnd.google-apps.document",
            "modifiedTime": "2026-12-21T00:00:00Z",
            "webViewLink": "https://docs.google.com/document/d/doc-1/edit",
        },
        "sheet-1": {
            "id": "sheet-1",
            "name": "Finances",
            "mimeType": "application/vnd.google-apps.spreadsheet",
            "modifiedTime": "2026-12-21T00:00:00Z",
            "webViewLink": "https://docs.google.com/spreadsheets/d/sheet-1/edit",
        },
        "slides-1": {
            "id": "slides-1",
            "name": "Deck",
            "mimeType": "application/vnd.google-apps.presentation",
            "modifiedTime": "2026-12-21T00:00:00Z",
            "webViewLink": "https://docs.google.com/presentation/d/slides-1/edit",
        },
        "pdf-1": {
            "id": "pdf-1",
            "name": "Invoice.pdf",
            "mimeType": "application/pdf",
            "size": str(len(pdf_bytes)),
            "modifiedTime": "2026-12-21T00:00:00Z",
            "webViewLink": "https://drive.google.com/file/d/pdf-1/view",
        },
        "txt-1": {
            "id": "txt-1",
            "name": "notes.txt",
            "mimeType": "text/plain",
            "size": "18",
            "modifiedTime": "2026-12-21T00:00:00Z",
            "webViewLink": "https://drive.google.com/file/d/txt-1/view",
        },
        "huge-txt": {
            "id": "huge-txt",
            "name": "big.log",
            "mimeType": "text/plain",
            "size": str(len(huge_text)),
            "modifiedTime": "2026-12-21T00:00:00Z",
            "webViewLink": "https://drive.google.com/file/d/huge-txt/view",
        },
        "giant-bin": {
            "id": "giant-bin",
            "name": "massive.txt",
            "mimeType": "text/plain",
            "size": str(MAX_READ_BYTES + 1024),
            "modifiedTime": "2026-12-21T00:00:00Z",
            "webViewLink": "https://drive.google.com/file/d/giant-bin/view",
        },
        "img-1": {
            "id": "img-1",
            "name": "photo.png",
            "mimeType": "image/png",
            "size": "2048",
            "modifiedTime": "2026-12-21T00:00:00Z",
            "webViewLink": "https://drive.google.com/file/d/img-1/view",
        },
    }

    def fake_drive(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        qs = parse_qs(parsed.query)
        parts = parsed.path.strip("/").split("/")
        # /drive/v3/files/{fid}/export
        if len(parts) >= 5 and parts[-1] == "export":
            fid = parts[-2]
            mt = qs.get("mimeType", [""])[0]
            if fid == "doc-1" and mt == "text/markdown":
                return httpx.Response(200, content=b"# Design Doc\n\nHello markdown.")
            if fid == "sheet-1" and mt == "text/csv":
                return httpx.Response(200, content=b"Metric,Value\nUsers,42\n")
            if fid == "sheet-1" and mt == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
                return httpx.Response(200, content=xlsx_bytes)
            if fid == "slides-1" and mt == "text/plain":
                return httpx.Response(200, content=b"Slide 1: Launch Plan\n")
            return httpx.Response(400, json={"error": {"message": f"Unsupported export {mt}"}})

        # /drive/v3/files/{fid}
        fid = parts[-1]
        if qs.get("alt") == ["media"]:
            if fid == "pdf-1":
                return httpx.Response(200, content=pdf_bytes)
            if fid == "txt-1":
                return httpx.Response(200, content=b"Plain text content")
            if fid == "huge-txt":
                return httpx.Response(200, content=huge_text)
            if fid == "giant-bin":
                return httpx.Response(200, content=b"X" * (MAX_READ_BYTES + 1024))
            return httpx.Response(404)

        if fid in files_meta:
            return httpx.Response(200, json=files_meta[fid])
        return httpx.Response(404)

    transport = httpx.MockTransport(fake_drive)
    async with _temp_store("gdrive") as store:
        await store.save_tokens(
            account="owner@example.com",
            scopes=list(SERVICE_SCOPES["gdrive"]),
            access_token="at-drive",
            refresh_token="rt-drive",
            expires_in=3600,
        )
        gclient = GoogleClient(
            store,
            service="gdrive",
            client_id="cid",
            client_secret="csec",
            http_client_factory=lambda: httpx.AsyncClient(transport=transport),
        )
        svc = GoogleDriveService(gclient)

        # 1. Google Doc -> markdown
        r_doc = json.loads((await svc.call_tool("read", {"file_id": "doc-1"})).content[0].text)
        assert r_doc["supported"] is True and r_doc["truncated"] is False
        assert "# Design Doc" in r_doc["content"]

        # 2. Google Sheet (default first sheet -> CSV)
        r_sh1 = json.loads((await svc.call_tool("read", {"file_id": "sheet-1"})).content[0].text)
        assert r_sh1["supported"] is True
        assert "Metric,Value" in r_sh1["content"] and "Users,42" in r_sh1["content"]

        # 3. Google Sheet (named sheet -> CSV from xlsx)
        r_sh2 = json.loads((await svc.call_tool("read", {"file_id": "sheet-1", "sheet": "Q4 Budget"})).content[0].text)
        assert r_sh2["supported"] is True
        assert "Item,Cost" in r_sh2["content"] and "Servers,120" in r_sh2["content"]

        # 3b. Missing named sheet returns clear error listing available sheets
        r_sh_bad = await svc.call_tool("read", {"file_id": "sheet-1", "sheet": "DoesNotExist"})
        assert r_sh_bad.is_error and "Q4 Budget" in r_sh_bad.content[0].text

        # 4. Google Slides -> plain text
        r_sl = json.loads((await svc.call_tool("read", {"file_id": "slides-1"})).content[0].text)
        assert r_sl["supported"] is True and "Launch Plan" in r_sl["content"]

        # 5. PDF -> extracted text
        r_pdf = json.loads((await svc.call_tool("read", {"file_id": "pdf-1"})).content[0].text)
        assert r_pdf["supported"] is True and "Hello from Drive PDF" in r_pdf["content"]

        # 6. Plain text
        r_txt = json.loads((await svc.call_tool("read", {"file_id": "txt-1"})).content[0].text)
        assert r_txt["supported"] is True and r_txt["content"] == "Plain text content"

        # 7. Char cap -> truncated + note
        r_huge = json.loads((await svc.call_tool("read", {"file_id": "huge-txt"})).content[0].text)
        assert r_huge["truncated"] is True
        assert r_huge.get("truncation_note")
        assert "...[truncated]..." in r_huge["content"]
        assert len(r_huge["content"]) <= MAX_READ_CHARS + 64

        # 8. Byte cap -> truncated + note (never exceeds cap)
        r_giant = json.loads((await svc.call_tool("read", {"file_id": "giant-bin"})).content[0].text)
        assert r_giant["truncated"] is True
        assert r_giant.get("truncation_note")
        assert len(r_giant["content"]) <= MAX_READ_CHARS + 64

        # 9. Unsupported binary type -> metadata + clear message (not an error crash)
        r_img_res = await svc.call_tool("read", {"file_id": "img-1"})
        assert not r_img_res.is_error
        r_img = json.loads(r_img_res.content[0].text)
        assert r_img["supported"] is False
        assert r_img["id"] == "img-1"
        assert r_img["name"] == "photo.png"
        assert r_img["mimeType"] == "image/png"
        assert r_img["webViewLink"] == "https://drive.google.com/file/d/img-1/view"
        assert "unsupported" in r_img["message"].lower()


async def test_gdrive_upload_text_base64_parent_and_size_cap() -> None:
    """gdrive_upload creates files via multipart upload (text and base64) with optional parent folder."""
    uploads: list[tuple[str, bytes]] = []

    def fake_drive(request: httpx.Request) -> httpx.Response:
        uploads.append((request.headers.get("content-type", ""), request.content))
        return httpx.Response(
            200,
            json={
                "id": f"up-{len(uploads)}",
                "name": "uploaded",
                "mimeType": "text/plain",
                "modifiedTime": "2026-12-21T12:00:00Z",
                "webViewLink": f"https://drive.google.com/file/d/up-{len(uploads)}/view",
                "size": str(len(request.content)),
            },
        )

    transport = httpx.MockTransport(fake_drive)
    async with _temp_store("gdrive") as store:
        await store.save_tokens(
            account="owner@example.com",
            scopes=list(SERVICE_SCOPES["gdrive"]),
            access_token="at-drive",
            refresh_token="rt-drive",
            expires_in=3600,
        )
        gclient = GoogleClient(
            store,
            service="gdrive",
            client_id="cid",
            client_secret="csec",
            http_client_factory=lambda: httpx.AsyncClient(transport=transport),
        )
        svc = GoogleDriveService(gclient)

        # 1. Text upload
        r1 = await svc.call_tool(
            "upload",
            {"name": "hello.md", "content": "# Hello\nWorld", "mime_type": "text/markdown"},
        )
        assert not r1.is_error, r1.content[0].text
        d1 = json.loads(r1.content[0].text)
        assert d1["uploaded"] is True and d1["id"] == "up-1"
        ct1, body1 = uploads[0]
        assert ct1.startswith("multipart/related; boundary=")
        assert b'"name": "hello.md"' in body1 or b'"name":"hello.md"' in body1
        assert b"# Hello\nWorld" in body1

        # 2. Base64 upload with parent folder
        raw_bin = b"\x00\x01\x02hello-binary\xff"
        r2 = await svc.call_tool(
            "upload",
            {
                "name": "data.bin",
                "content": base64.b64encode(raw_bin).decode("ascii"),
                "encoding": "base64",
                "mime_type": "application/octet-stream",
                "parent_id": "folder-99",
            },
        )
        assert not r2.is_error, r2.content[0].text
        ct2, body2 = uploads[1]
        assert ct2.startswith("multipart/related; boundary=")
        assert b'"parents": ["folder-99"]' in body2 or b'"parents":["folder-99"]' in body2
        assert raw_bin in body2

        # 3. Invalid base64 rejected
        r_bad = await svc.call_tool(
            "upload",
            {"name": "bad.bin", "content": "!!!not-base64!!!", "encoding": "base64"},
        )
        assert r_bad.is_error

        # 4. Oversized upload rejected without calling Google
        r_big = await svc.call_tool(
            "upload",
            {"name": "too-big.txt", "content": "A" * (MAX_UPLOAD_BYTES + 10)},
        )
        assert r_big.is_error
        assert len(uploads) == 2


async def test_gdrive_oauth_ui_healthz_needs_reauth_and_mcp_e2e() -> None:
    """Full /admin/m/gdrive OAuth UI, /healthz status hook, MCP calls, and invalid_grant -> needs_reauth."""
    state_box: dict[str, Any] = {"revoke_refresh": False, "valid_access": "at-gd-1"}

    def fake_google(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            body = parse_qs(request.content.decode("utf-8"))
            grant = body.get("grant_type", [""])[0]
            if grant == "authorization_code":
                return httpx.Response(
                    200,
                    json={
                        "access_token": state_box["valid_access"],
                        "refresh_token": "rt-gd-secret",
                        "expires_in": 3600,
                        "scope": " ".join(SERVICE_SCOPES["gdrive"]),
                    },
                )
            if grant == "refresh_token":
                if state_box["revoke_refresh"]:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                return httpx.Response(
                    200,
                    json={"access_token": "at-gd-refreshed", "expires_in": 3600},
                )
        if url.startswith("https://www.googleapis.com/drive/v3/about"):
            return httpx.Response(200, json={"user": {"emailAddress": "drive-owner@example.com"}})
        if url.startswith("https://www.googleapis.com/drive/v3/files"):
            if request.headers.get("authorization") != f"Bearer {state_box['valid_access']}":
                return httpx.Response(401, json={"error": {"message": "Invalid Credentials"}})
            return httpx.Response(200, json={"files": []})
        return httpx.Response(404)

    transport = httpx.MockTransport(fake_google)

    async with _temp_store("gdrive") as store:
        gclient = GoogleClient(
            store,
            service="gdrive",
            client_id="gd-cid",
            client_secret="gd-csec",
            http_client_factory=lambda: httpx.AsyncClient(transport=transport),
        )
        drive_svc = GoogleDriveService(gclient)
        ui_app = create_ui_app(gclient, service="gdrive", module_secret=SECRET)
        mcp_app = create_mcp_app(drive_svc, service="gdrive", module_secret=SECRET)

        hdr, sig = sign_http_caller(SECRET, principal_id="p-1", client_id="owner", client_name="owner")
        ui_hdrs = {
            HTTP_CALLER_HEADER: hdr,
            HTTP_CALLER_SIGNATURE_HEADER: sig,
            "X-Forwarded-Prefix": "/admin/m/gdrive",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "zos.example.com",
        }

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ui_app), base_url="http://gdrive.local"
        ) as ui:
            # 1. Not connected -> /healthz reports not_connected
            h0 = await ui.get("/healthz")
            assert h0.status_code == 200
            assert h0.json()["connection"]["status"] == "not_connected"

            # 2. UI page shows Google Drive + Connect flow
            r_idx = await ui.get("/", headers=ui_hdrs)
            assert r_idx.status_code == 200
            assert "Google Drive" in r_idx.text
            assert "https://zos.example.com/admin/m/gdrive/callback" in r_idx.text
            csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_idx.text).group(1)
            cookie_hdrs = {**ui_hdrs, "Cookie": f"google_csrf={csrf}"}

            r_conn = await ui.post(
                "/connect", headers=cookie_hdrs, data={"csrf_token": csrf}, follow_redirects=False
            )
            assert r_conn.status_code == 302
            qs = parse_qs(urlparse(r_conn.headers["location"]).query)
            assert set(qs["scope"][0].split()) == set(SERVICE_SCOPES["gdrive"])
            assert qs.get("access_type") == ["offline"]
            assert qs.get("prompt") == ["consent"]

            r_cb = await ui.get(
                "/callback",
                headers=cookie_hdrs,
                params={"code": "gd-code", "state": qs["state"][0]},
                follow_redirects=False,
            )
            assert r_cb.status_code == 303 and "notice=" in r_cb.headers["location"]

            h1 = await ui.get("/healthz")
            assert h1.json()["connection"]["status"] == "connected"
            r_after = await ui.get("/", headers=cookie_hdrs)
            assert "Connected" in r_after.text and "drive-owner@example.com" in r_after.text

        # 3. MCP server exposes 4 tools and enforces caller signature; invalid_grant flips to needs_reauth
        port = _free_port()
        srv = uvicorn.Server(uvicorn.Config(mcp_app, host="127.0.0.1", port=port, log_level="warning"))
        task = asyncio.create_task(srv.serve())
        base = f"http://127.0.0.1:{port}"
        try:
            async with httpx.AsyncClient() as hc:
                for _ in range(50):
                    try:
                        if (await hc.get(f"{base}/healthz")).status_code == 200:
                            break
                    except Exception:
                        await asyncio.sleep(0.05)

            def meta_for(tool: str, args: dict[str, Any]) -> types.RequestParamsMeta:
                env = sign_mcp_caller(
                    SECRET,
                    principal_id="p-1",
                    client_id="c-1",
                    client_name="claude",
                    tool=tool,
                    args=args,
                )
                return cast(types.RequestParamsMeta, {MCP_CALLER_META_KEY: env})

            async with (
                streamable_http_client(f"{base}/mcp") as (r, w),
                ClientSession(r, w) as sess,
            ):
                await sess.initialize()
                tools = {t.name for t in (await sess.list_tools()).tools}
                assert tools == {"search", "list", "read", "upload"}

                # Unsigned call refused
                r_un = await sess.call_tool("list", {})
                assert r_un.is_error and "CALLER_REQUIRED" in r_un.content[0].text

                # Signed call succeeds
                r_ok = await sess.call_tool("list", {}, meta=meta_for("list", {}))
                assert not r_ok.is_error

                # Trigger 401 -> refresh -> invalid_grant -> needs_reauth
                state_box["valid_access"] = "expired"
                state_box["revoke_refresh"] = True
                r_rev = await sess.call_tool("list", {}, meta=meta_for("list", {}))
                assert r_rev.is_error and "/admin/m/gdrive" in r_rev.content[0].text
        finally:
            srv.should_exit = True
            await task

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ui_app), base_url="http://gdrive.local"
        ) as ui:
            h2 = await ui.get("/healthz")
            assert h2.json()["connection"]["status"] == "needs_reauth"
            assert "invalid_grant" in h2.json()["connection"].get("detail", "")
            r_err = await ui.get("/", headers=ui_hdrs)
            assert "Needs re-auth" in r_err.text
            assert "Google revoked or expired the token" in r_err.text
            assert "drive-owner@example.com" in r_err.text
