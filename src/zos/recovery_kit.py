"""Versioned ZOS recovery kit (`zosrk1-...`) encoding `ZOS_SECRET_KEY` and `ZOS_BACKUP_KEY`."""

from __future__ import annotations

import base64
import hmac
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from zos.envfile import read_env_file, update_env_file

RECOVERY_KIT_VERSION = 1
RECOVERY_KIT_PREFIX = f"zosrk{RECOVERY_KIT_VERSION}-"
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class RecoveryKitConflictError(ValueError):
    """Raised when a recovery kit conflicts with existing keys in `.env`."""


@dataclass(frozen=True, slots=True)
class RecoveryKitKeys:
    secret_key: str
    backup_key: str


def _validate_key_value(name: str, value: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{name} must be non-empty.")
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{name} contains whitespace or control characters.")
    return cleaned


def encode_recovery_kit(*, secret_key: str, backup_key: str) -> str:
    """Encode ZOS_SECRET_KEY and ZOS_BACKUP_KEY into a compact versioned recovery kit string."""
    s = _validate_key_value("ZOS_SECRET_KEY", secret_key)
    b = _validate_key_value("ZOS_BACKUP_KEY", backup_key)
    payload = json.dumps(
        {"v": RECOVERY_KIT_VERSION, "s": s, "b": b},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{RECOVERY_KIT_PREFIX}{encoded}"


def decode_recovery_kit(kit: str) -> RecoveryKitKeys:
    """Decode and strictly validate a `zosrk1-...` recovery kit string."""
    if not isinstance(kit, str):
        raise ValueError("Recovery kit must be a string.")
    cleaned = kit.strip()
    if not cleaned:
        raise ValueError("Recovery kit cannot be empty.")
    if not cleaned.startswith(RECOVERY_KIT_PREFIX):
        raise ValueError(
            f"Unsupported or invalid recovery kit format (expected prefix '{RECOVERY_KIT_PREFIX}')."
        )
    body = cleaned[len(RECOVERY_KIT_PREFIX) :]
    if not body or not _B64URL_RE.match(body):
        raise ValueError("Invalid recovery kit encoding.")

    padded = body + "=" * ((-len(body)) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Corrupted or truncated recovery kit.") from exc

    if not isinstance(data, dict) or set(data.keys()) != {"v", "s", "b"}:
        raise ValueError("Invalid recovery kit payload structure.")
    version = data.get("v")
    if type(version) is not int or version != RECOVERY_KIT_VERSION:
        raise ValueError(f"Unsupported recovery kit version: {version!r}")

    secret_key = _validate_key_value("ZOS_SECRET_KEY", data["s"])
    backup_key = _validate_key_value("ZOS_BACKUP_KEY", data["b"])
    return RecoveryKitKeys(secret_key=secret_key, backup_key=backup_key)


def apply_recovery_kit_to_env(
    env_path: Path, kit: str
) -> Literal["restored", "unchanged"]:
    """Apply a recovery kit to `.env` safely without overwriting differing existing keys.

    - If `.env` already has a non-empty `ZOS_SECRET_KEY` or `ZOS_BACKUP_KEY` whose value
      differs from the kit, raises `RecoveryKitConflictError` (never including key values).
    - If `.env` already holds identical values for both keys, returns `"unchanged"` as a no-op.
    - Otherwise atomically writes both keys with mode `0600` and returns `"restored"`.
    """
    keys = decode_recovery_kit(kit)
    existing = read_env_file(env_path)
    existing_secret = existing.get("ZOS_SECRET_KEY", "").strip()
    existing_backup = existing.get("ZOS_BACKUP_KEY", "").strip()

    conflicts: list[str] = []
    if existing_secret and not hmac.compare_digest(existing_secret, keys.secret_key):
        conflicts.append("ZOS_SECRET_KEY")
    if existing_backup and not hmac.compare_digest(existing_backup, keys.backup_key):
        conflicts.append("ZOS_BACKUP_KEY")

    if conflicts:
        joined = " and ".join(conflicts)
        raise RecoveryKitConflictError(
            f"Refusing to overwrite existing {joined} in {env_path} with a different recovery kit. "
            "Overwriting keys on an existing host breaks encrypted vault credentials and backups."
        )

    if (
        existing_secret
        and existing_backup
        and hmac.compare_digest(existing_secret, keys.secret_key)
        and hmac.compare_digest(existing_backup, keys.backup_key)
    ):
        return "unchanged"

    update_env_file(
        env_path,
        {
            "ZOS_SECRET_KEY": (keys.secret_key, False),
            "ZOS_BACKUP_KEY": (keys.backup_key, False),
        },
    )
    return "restored"
