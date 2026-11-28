"""Validation shared by the MCP, owner HTTP and storage entry points."""

import base64
import json
import re
from pathlib import PurePosixPath

FILE_BYTES = 2 * 1024 * 1024
APP_BYTES = 10 * 1024 * 1024
APP_FILES = 200
DOC_BYTES = 256 * 1024
APP_DOCS = 10_000
MIME = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".woff2": "font/woff2",
}
BINARY = {"image/png", "image/jpeg", "image/webp", "image/x-icon", "font/woff2"}


def slug(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name):
        raise ValueError("Invalid app slug")
    return name


def file_type(path):
    if (
        not isinstance(path, str)
        or len(path) > 512
        or not all(re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_. -]*", part) for part in path.split("/"))
    ):
        raise ValueError("Use a safe relative file path without dot segments or hidden files")
    mime = MIME.get(PurePosixPath(path).suffix.lower())
    if not mime:
        raise ValueError("Unsupported file extension")
    return mime


def decode_file(f):
    path = f["path"]
    mime = file_type(path)
    content = f["content"]
    if f.get("encoding", "utf8") == "base64":
        if len(content) > 4 * ((FILE_BYTES + 2) // 3):
            raise ValueError("File exceeds 2 MiB")
        try:
            raw = base64.b64decode(content, validate=True)
        except ValueError as exc:
            raise ValueError("Invalid base64 content") from exc
    else:
        raw = content.encode()
    if len(raw) > FILE_BYTES:
        raise ValueError("File exceeds 2 MiB")
    if mime not in BINARY:
        raw.decode("utf-8")  # Validate before storing or rendering.
    return path, mime, raw


def key(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 200 or "\x00" in value:
        raise ValueError("Collection and document IDs must be strings of 1 to 200 characters")
    return value


def check_object(doc):
    if not isinstance(doc, dict):
        raise ValueError("Expected a JSON object")
    encoded = json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(encoded) > DOC_BYTES:
        raise ValueError("JSON object exceeds 256 KiB")
    return doc
