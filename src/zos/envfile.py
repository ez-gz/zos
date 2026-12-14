"""Atomic, permission-preserving `.env` file reader and updater."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def read_env_file(path: Path) -> dict[str, str]:
    """Read key=value pairs from a `.env` file, stripping optional matching quotes."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def update_env_file(path: Path, updates: dict[str, tuple[str, bool]]) -> None:
    """Atomically update keys in a `.env` file while preserving other lines and 0600 mode.

    `updates` maps `KEY -> (value, quote_single)`.
    """
    if not updates:
        return
    for key, (val, quote_single) in updates.items():
        if "\n" in val or "\r" in val:
            raise ValueError(f"Environment value for {key} cannot contain newlines.")
        if quote_single and "'" in val:
            raise ValueError(f"Single-quoted environment value for {key} cannot contain single quotes.")

    existing_lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    remaining = dict(updates)
    out_lines: list[str] = []

    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                val, quote_single = remaining.pop(key)
                rendered = f"{key}='{val}'" if quote_single else f"{key}={val}"
                out_lines.append(rendered)
                continue
        out_lines.append(line)

    for key, (val, quote_single) in remaining.items():
        rendered = f"{key}='{val}'" if quote_single else f"{key}={val}"
        out_lines.append(rendered)

    content = "\n".join(out_lines) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
