"""Google Drive REST v3 API tools (`search`, `list`, `read`, `upload`) for the ZOS Google module."""

from __future__ import annotations

import base64
import binascii
import csv
import io
import json
import secrets
import xml.etree.ElementTree as ET
import zipfile
from typing import Any
from urllib.parse import quote

import mcp_types as types
from pypdf import PdfReader

from zos_google.oauth import GoogleAPIError, GoogleClient

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50
MAX_READ_BYTES = 5 * 1024 * 1024  # 5 MiB download / export cap
MAX_READ_CHARS = 32 * 1024  # 32 KiB returned text cap
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MiB upload cap

GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
GOOGLE_SHEET_MIME = "application/vnd.google-apps.spreadsheet"
GOOGLE_SLIDES_MIME = "application/vnd.google-apps.presentation"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PDF_MIME = "application/pdf"

FILE_LIST_FIELDS = "nextPageToken, files(id, name, mimeType, modifiedTime, webViewLink, size)"
FILE_META_FIELDS = "id, name, mimeType, modifiedTime, webViewLink, size"

_TEXT_EXACT_MIMES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/ecmascript",
        "application/x-javascript",
        "application/x-yaml",
        "application/yaml",
        "application/toml",
        "application/csv",
        "application/markdown",
        "application/x-sh",
        "application/sql",
    }
)

_XLSX_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XLSX_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _escape_drive_q(value: str) -> str:
    """Escape a string literal for Google Drive `q` syntax (single-quoted string)."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _is_readable_text_mime(mime_type: str) -> bool:
    mt = mime_type.strip().lower().split(";", 1)[0].strip()
    if mt.startswith("text/"):
        return True
    if mt in _TEXT_EXACT_MIMES:
        return True
    return mt.endswith(("+json", "+xml", "+yaml"))


def _format_file_item(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": raw.get("id"),
        "name": raw.get("name", ""),
        "mimeType": raw.get("mimeType", ""),
        "modifiedTime": raw.get("modifiedTime"),
        "webViewLink": raw.get("webViewLink"),
    }
    if raw.get("size") is not None:
        out["size"] = str(raw["size"])
    return out


def _col_ref_to_index(cell_ref: str) -> int:
    """Convert an Excel cell reference like 'AB12' to a 0-based column index."""
    col = 0
    for ch in cell_ref:
        if "A" <= ch <= "Z":
            col = col * 26 + (ord(ch) - ord("A") + 1)
        elif "a" <= ch <= "z":
            col = col * 26 + (ord(ch) - ord("a") + 1)
        else:
            break
    return max(0, col - 1)


def extract_xlsx_sheet_as_csv(xlsx_bytes: bytes, *, sheet_name: str) -> str:
    """Extract a named worksheet from an `.xlsx` workbook as CSV using Python stdlib only."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(xlsx_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("Spreadsheet export was not a valid .xlsx archive.") from exc

    with zf:
        try:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        except (KeyError, ET.ParseError) as exc:
            raise ValueError("Spreadsheet export is missing workbook metadata.") from exc

        rel_targets: dict[str, str] = {}
        for rel in rels_root.findall(f"{{{_XLSX_PKG_REL_NS}}}Relationship"):
            rid = rel.attrib.get("Id")
            target = rel.attrib.get("Target")
            if rid and target:
                rel_targets[rid] = target

        sheets: list[tuple[str, str]] = []
        for sheet_el in wb_root.findall(f".//{{{_XLSX_MAIN_NS}}}sheet"):
            name = sheet_el.attrib.get("name", "")
            rid = sheet_el.attrib.get(f"{{{_XLSX_REL_NS}}}id", "")
            if name and rid in rel_targets:
                sheets.append((name, rel_targets[rid]))

        target_path: str | None = None
        for name, target in sheets:
            if name == sheet_name:
                target_path = target
                break
        if target_path is None:
            for name, target in sheets:
                if name.lower() == sheet_name.lower():
                    target_path = target
                    break
        if target_path is None:
            available = [name for name, _ in sheets]
            raise ValueError(
                f"Sheet {sheet_name!r} not found. Available sheets: {', '.join(available) or '(none)'}"
            )

        norm_target = target_path.lstrip("/")
        if not norm_target.startswith("xl/"):
            norm_target = f"xl/{norm_target}"

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{{{_XLSX_MAIN_NS}}}si"):
                text_parts = [t.text or "" for t in si.iter(f"{{{_XLSX_MAIN_NS}}}t")]
                shared_strings.append("".join(text_parts))

        ws_root = ET.fromstring(zf.read(norm_target))
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        for row_el in ws_root.findall(f".//{{{_XLSX_MAIN_NS}}}sheetData/{{{_XLSX_MAIN_NS}}}row"):
            row_cells: dict[int, str] = {}
            next_col = 0
            for cell_el in row_el.findall(f"{{{_XLSX_MAIN_NS}}}c"):
                ref = cell_el.attrib.get("r", "")
                col_idx = _col_ref_to_index(ref) if ref else next_col
                next_col = col_idx + 1
                ctype = cell_el.attrib.get("t", "")
                val = ""
                if ctype == "s":
                    v_el = cell_el.find(f"{{{_XLSX_MAIN_NS}}}v")
                    if v_el is not None and v_el.text is not None:
                        try:
                            val = shared_strings[int(v_el.text)]
                        except (ValueError, IndexError):
                            val = v_el.text
                elif ctype == "inlineStr":
                    val = "".join(t.text or "" for t in cell_el.iter(f"{{{_XLSX_MAIN_NS}}}t"))
                elif ctype == "b":
                    v_el = cell_el.find(f"{{{_XLSX_MAIN_NS}}}v")
                    val = "TRUE" if (v_el is not None and v_el.text == "1") else "FALSE"
                else:
                    v_el = cell_el.find(f"{{{_XLSX_MAIN_NS}}}v")
                    if v_el is not None and v_el.text is not None:
                        val = v_el.text
                row_cells[col_idx] = val
            if row_cells:
                max_col = max(row_cells)
                writer.writerow([row_cells.get(i, "") for i in range(max_col + 1)])
            else:
                writer.writerow([])
        return buf.getvalue()


def extract_pdf_text(pdf_bytes: bytes) -> str:
    """Extract text from PDF bytes using pypdf."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages: list[str] = []
    for page in reader.pages:
        txt = (page.extract_text() or "").strip()
        if txt:
            pages.append(txt)
    return "\n\n".join(pages)


GDRIVE_TOOLS: list[types.Tool] = [
    types.Tool(
        name="search",
        description="Search Google Drive files by name or full text, returning id, name, mimeType, modifiedTime, and webViewLink (paged).",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search text to match in file name or content."},
                "search_in": {
                    "type": "string",
                    "enum": ["all", "name", "full_text"],
                    "default": "all",
                    "description": "Where to match query: 'all' (name or fullText), 'name', or 'full_text'.",
                },
                "mime_type": {
                    "type": "string",
                    "description": "Optional MIME type filter (e.g. 'application/vnd.google-apps.document').",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_PAGE_SIZE,
                    "default": DEFAULT_PAGE_SIZE,
                    "description": f"Maximum files per page (1..{MAX_PAGE_SIZE}, default {DEFAULT_PAGE_SIZE}).",
                },
                "page_token": {
                    "type": "string",
                    "description": "Opaque next_page_token from a previous search response.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    ),
    types.Tool(
        name="list",
        description="List children of a Google Drive folder (defaults to 'root'), returning id, name, mimeType, modifiedTime, and webViewLink.",
        input_schema={
            "type": "object",
            "properties": {
                "folder_id": {
                    "type": "string",
                    "default": "root",
                    "description": "Drive folder ID (default 'root' for My Drive root).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_PAGE_SIZE,
                    "default": DEFAULT_PAGE_SIZE,
                    "description": f"Maximum items per page (1..{MAX_PAGE_SIZE}, default {DEFAULT_PAGE_SIZE}).",
                },
                "page_token": {
                    "type": "string",
                    "description": "Opaque next_page_token from a previous list response.",
                },
            },
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    ),
    types.Tool(
        name="read",
        description=(
            "Read a Google Drive file by ID. Exports Docs as markdown/text, Sheets as CSV "
            "(first sheet by default, or a named tab via 'sheet'), Slides as plain text, "
            "and extracts text from PDFs and text files with byte/char caps. "
            "Unsupported types return metadata and a clear message."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "description": "Google Drive file ID."},
                "sheet": {
                    "type": "string",
                    "description": "Optional worksheet/tab name when reading a Google Sheet.",
                },
            },
            "required": ["file_id"],
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    ),
    types.Tool(
        name="upload",
        description="Upload/create a new file in Google Drive (requires drive.file scope and owner approval).",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "File name to create in Drive."},
                "content": {
                    "type": "string",
                    "description": "File content as UTF-8 text (default) or base64 when encoding='base64'.",
                },
                "encoding": {
                    "type": "string",
                    "enum": ["text", "base64"],
                    "default": "text",
                    "description": "Encoding of 'content': 'text' (UTF-8) or 'base64'.",
                },
                "mime_type": {
                    "type": "string",
                    "default": "text/plain",
                    "description": "MIME type of the uploaded file (e.g. 'text/plain', 'text/markdown', 'application/pdf').",
                },
                "mimeType": {
                    "type": "string",
                    "description": "Alias for mime_type.",
                },
                "parent_id": {
                    "type": "string",
                    "description": "Optional parent Google Drive folder ID.",
                },
                "parent_folder_id": {
                    "type": "string",
                    "description": "Alias for parent_id.",
                },
            },
            "required": ["name", "content"],
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            open_world_hint=True,
        ),
    ),
]


class GoogleDriveService:
    """Executes Google Drive REST v3 tools using the module's `GoogleClient`."""

    def __init__(self, client: GoogleClient) -> None:
        self.client = client

    async def list_tools(self) -> list[types.Tool]:
        return list(GDRIVE_TOOLS)

    async def call_tool(self, name: str, args: dict[str, Any]) -> types.CallToolResult:
        try:
            if name == "search":
                return await self._search(args)
            if name == "list":
                return await self._list(args)
            if name == "read":
                return await self._read(args)
            if name == "upload":
                return await self._upload(args)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Unknown gdrive tool: {name}")],
                is_error=True,
            )
        except Exception as exc:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"gdrive_{name} error: {exc}")],
                is_error=True,
            )

    async def _search(self, args: dict[str, Any]) -> types.CallToolResult:
        unknown = set(args) - {"query", "search_in", "mime_type", "limit", "page_token"}
        if unknown:
            raise ValueError(f"Unknown argument(s) for gdrive_search: {', '.join(sorted(unknown))}")
        query = str(args.get("query", "")).strip()
        if not query:
            raise ValueError("query is required")

        search_in = str(args.get("search_in") or "all").strip().lower()
        if search_in not in ("all", "name", "full_text"):
            raise ValueError("search_in must be 'all', 'name', or 'full_text'")

        escaped = _escape_drive_q(query)
        if search_in == "name":
            clauses = [f"name contains '{escaped}'"]
        elif search_in == "full_text":
            clauses = [f"fullText contains '{escaped}'"]
        else:
            clauses = [f"(name contains '{escaped}' or fullText contains '{escaped}')"]

        mime_type = str(args.get("mime_type") or "").strip()
        if mime_type:
            clauses.append(f"mimeType = '{_escape_drive_q(mime_type)}'")
        clauses.append("trashed = false")

        raw_limit = args.get("limit")
        limit = max(1, min(int(DEFAULT_PAGE_SIZE if raw_limit is None else raw_limit), MAX_PAGE_SIZE))
        params: dict[str, Any] = {
            "q": " and ".join(clauses),
            "pageSize": limit,
            "fields": FILE_LIST_FIELDS,
            "orderBy": "modifiedTime desc",
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
        }
        page_token = str(args.get("page_token") or "").strip()
        if page_token:
            params["pageToken"] = page_token

        data = await self.client.api_request(
            "GET",
            f"{self.client.gdrive_api_base}/files",
            params=params,
        )
        items = [_format_file_item(f) for f in (data.get("files") or []) if isinstance(f, dict)]
        out = {
            "count": len(items),
            "next_page_token": data.get("nextPageToken") or None,
            "files": items,
        }
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(out, indent=2))]
        )

    async def _list(self, args: dict[str, Any]) -> types.CallToolResult:
        unknown = set(args) - {"folder_id", "limit", "page_token"}
        if unknown:
            raise ValueError(f"Unknown argument(s) for gdrive_list: {', '.join(sorted(unknown))}")
        folder_id = str(args.get("folder_id") or "root").strip() or "root"
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in folder_id):
            raise ValueError("Invalid folder_id")

        raw_limit = args.get("limit")
        limit = max(1, min(int(DEFAULT_PAGE_SIZE if raw_limit is None else raw_limit), MAX_PAGE_SIZE))
        params: dict[str, Any] = {
            "q": f"'{_escape_drive_q(folder_id)}' in parents and trashed = false",
            "pageSize": limit,
            "fields": FILE_LIST_FIELDS,
            "orderBy": "folder, name",
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
        }
        page_token = str(args.get("page_token") or "").strip()
        if page_token:
            params["pageToken"] = page_token

        data = await self.client.api_request(
            "GET",
            f"{self.client.gdrive_api_base}/files",
            params=params,
        )
        items = [_format_file_item(f) for f in (data.get("files") or []) if isinstance(f, dict)]
        out = {
            "folder_id": folder_id,
            "count": len(items),
            "next_page_token": data.get("nextPageToken") or None,
            "files": items,
        }
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(out, indent=2))]
        )

    async def _read(self, args: dict[str, Any]) -> types.CallToolResult:
        unknown = set(args) - {"file_id", "sheet"}
        if unknown:
            raise ValueError(f"Unknown argument(s) for gdrive_read: {', '.join(sorted(unknown))}")
        file_id = str(args.get("file_id", "")).strip()
        if not file_id:
            raise ValueError("file_id is required")
        sheet_name = str(args.get("sheet") or "").strip() or None

        fid = quote(file_id, safe="")
        base = self.client.gdrive_api_base
        meta = await self.client.api_request(
            "GET",
            f"{base}/files/{fid}",
            params={"fields": FILE_META_FIELDS, "supportsAllDrives": "true"},
        )
        mime_type = str(meta.get("mimeType") or "")
        file_info = _format_file_item(meta)

        byte_truncated = False
        exported_as: str | None = None
        text_content: str

        if mime_type == GOOGLE_DOC_MIME:
            try:
                raw, byte_truncated = await self.client.api_request_bytes(
                    "GET",
                    f"{base}/files/{fid}/export",
                    params={"mimeType": "text/markdown"},
                    max_bytes=MAX_READ_BYTES,
                )
                exported_as = "text/markdown"
            except GoogleAPIError as exc:
                if exc.status_code != 400:
                    raise
                raw, byte_truncated = await self.client.api_request_bytes(
                    "GET",
                    f"{base}/files/{fid}/export",
                    params={"mimeType": "text/plain"},
                    max_bytes=MAX_READ_BYTES,
                )
                exported_as = "text/plain"
            text_content = raw.decode("utf-8", errors="replace")

        elif mime_type == GOOGLE_SHEET_MIME:
            if sheet_name:
                raw, byte_truncated = await self.client.api_request_bytes(
                    "GET",
                    f"{base}/files/{fid}/export",
                    params={"mimeType": XLSX_MIME},
                    max_bytes=MAX_READ_BYTES,
                )
                if byte_truncated:
                    raise ValueError(
                        f"Spreadsheet exceeds the {MAX_READ_BYTES // (1024 * 1024)} MiB export cap "
                        "required to extract a named sheet."
                    )
                text_content = extract_xlsx_sheet_as_csv(raw, sheet_name=sheet_name)
                exported_as = f"text/csv (sheet: {sheet_name})"
            else:
                raw, byte_truncated = await self.client.api_request_bytes(
                    "GET",
                    f"{base}/files/{fid}/export",
                    params={"mimeType": "text/csv"},
                    max_bytes=MAX_READ_BYTES,
                )
                exported_as = "text/csv"
                text_content = raw.decode("utf-8", errors="replace")

        elif mime_type == GOOGLE_SLIDES_MIME:
            raw, byte_truncated = await self.client.api_request_bytes(
                "GET",
                f"{base}/files/{fid}/export",
                params={"mimeType": "text/plain"},
                max_bytes=MAX_READ_BYTES,
            )
            exported_as = "text/plain"
            text_content = raw.decode("utf-8", errors="replace")

        elif mime_type == PDF_MIME:
            raw, byte_truncated = await self.client.api_request_bytes(
                "GET",
                f"{base}/files/{fid}",
                params={"alt": "media", "supportsAllDrives": "true"},
                max_bytes=MAX_READ_BYTES,
            )
            if byte_truncated:
                out = {
                    **file_info,
                    "supported": True,
                    "truncated": True,
                    "truncation_note": (
                        f"PDF exceeds the {MAX_READ_BYTES // (1024 * 1024)} MiB download cap; "
                        "open in Drive via webViewLink."
                    ),
                    "content": "\n...[truncated]...",
                }
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(out, indent=2))]
                )
            text_content = extract_pdf_text(raw)
            exported_as = "text/plain (extracted from PDF)"

        elif _is_readable_text_mime(mime_type):
            raw, byte_truncated = await self.client.api_request_bytes(
                "GET",
                f"{base}/files/{fid}",
                params={"alt": "media", "supportsAllDrives": "true"},
                max_bytes=MAX_READ_BYTES,
            )
            text_content = raw.decode("utf-8", errors="replace")
            exported_as = mime_type

        else:
            out = {
                **file_info,
                "supported": False,
                "message": (
                    f"Unsupported file type '{mime_type or 'unknown'}' for text reading. "
                    "Supported types: Google Docs, Sheets, Slides, PDFs, and text files. "
                    "Open in Drive via webViewLink."
                ),
            }
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(out, indent=2))]
            )

        char_truncated = len(text_content) > MAX_READ_CHARS
        truncated = byte_truncated or char_truncated
        truncation_reasons: list[str] = []
        if byte_truncated:
            truncation_reasons.append(f"byte cap ({MAX_READ_BYTES} bytes)")
        if char_truncated:
            truncation_reasons.append(f"char cap ({MAX_READ_CHARS} chars)")
            text_content = text_content[:MAX_READ_CHARS]
        if truncated:
            text_content = f"{text_content}\n...[truncated]..."

        out = {
            **file_info,
            "exportedAs": exported_as,
            "supported": True,
            "truncated": truncated,
            "content": text_content,
        }
        if truncated:
            out["truncation_note"] = f"Content truncated at {' and '.join(truncation_reasons)}."
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(out, indent=2))]
        )

    async def _upload(self, args: dict[str, Any]) -> types.CallToolResult:
        unknown = set(args) - {
            "name",
            "content",
            "encoding",
            "mime_type",
            "mimeType",
            "parent_id",
            "parent_folder_id",
        }
        if unknown:
            raise ValueError(f"Unknown argument(s) for gdrive_upload: {', '.join(sorted(unknown))}")

        name = str(args.get("name", "")).strip()
        if not name:
            raise ValueError("name is required")
        if "content" not in args or not isinstance(args["content"], str):
            raise ValueError("content must be a string")
        raw_content: str = args["content"]

        encoding = str(args.get("encoding") or "text").strip().lower()
        if encoding not in ("text", "base64"):
            raise ValueError("encoding must be 'text' or 'base64'")

        if encoding == "base64":
            try:
                body_bytes = base64.b64decode(raw_content.encode("ascii"), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("Invalid base64 content") from exc
        else:
            body_bytes = raw_content.encode("utf-8")

        if len(body_bytes) > MAX_UPLOAD_BYTES:
            raise ValueError(
                f"Upload exceeds maximum size of {MAX_UPLOAD_BYTES} bytes (got {len(body_bytes)} bytes)"
            )

        mime_type = str(args.get("mime_type") or args.get("mimeType") or "text/plain").strip() or "text/plain"
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in mime_type):
            raise ValueError("Invalid mime_type")

        parent_id = str(args.get("parent_id") or args.get("parent_folder_id") or "").strip() or None
        metadata: dict[str, Any] = {"name": name, "mimeType": mime_type}
        if parent_id:
            metadata["parents"] = [parent_id]

        boundary = f"zos_gdrive_{secrets.token_hex(12)}"
        meta_json = json.dumps(metadata, separators=(",", ":")).encode("utf-8")
        multipart_body = (
            f"--{boundary}\r\n"
            "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        ).encode("ascii") + meta_json + (
            f"\r\n--{boundary}\r\n"
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("ascii") + body_bytes + f"\r\n--{boundary}--\r\n".encode("ascii")

        resp_bytes, _ = await self.client.api_request_bytes(
            "POST",
            f"{self.client.gdrive_upload_base}/files",
            params={
                "uploadType": "multipart",
                "fields": FILE_META_FIELDS,
                "supportsAllDrives": "true",
            },
            content=multipart_body,
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        )
        created = json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}
        out = {"uploaded": True, **_format_file_item(created)}
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(out, indent=2))]
        )
