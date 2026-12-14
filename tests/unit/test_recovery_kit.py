"""Unit tests for ZOS recovery kit encoding, validation, and TTY-only CLI export."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from zos import cli as zos_cli
from zos.recovery_kit import (
    RECOVERY_KIT_PREFIX,
    RecoveryKitKeys,
    decode_recovery_kit,
    encode_recovery_kit,
)


def test_recovery_kit_round_trip() -> None:
    secret_key = base64.urlsafe_b64encode(b"s" * 32).decode("ascii")
    backup_key = base64.urlsafe_b64encode(b"b" * 32).decode("ascii")

    kit = encode_recovery_kit(secret_key=secret_key, backup_key=backup_key)
    assert kit.startswith(RECOVERY_KIT_PREFIX)
    assert "=" not in kit[len(RECOVERY_KIT_PREFIX) :]

    decoded = decode_recovery_kit(f"  {kit}\n")
    assert decoded == RecoveryKitKeys(secret_key=secret_key, backup_key=backup_key)


@pytest.mark.parametrize(
    "bad_kit",
    [
        "",
        "   ",
        "zosrk2-eyJ2IjoyLCJzIjoiYSIsImIiOiJiIn0",
        "not-a-kit",
        "zosrk1-",
        "zosrk1-!!!invalid-base64!!!",
        "zosrk1-" + base64.urlsafe_b64encode(b"not json").decode().rstrip("="),
        "zosrk1-"
        + base64.urlsafe_b64encode(json.dumps({"v": 2, "s": "a", "b": "b"}).encode())
        .decode()
        .rstrip("="),
        "zosrk1-"
        + base64.urlsafe_b64encode(json.dumps({"v": True, "s": "a", "b": "b"}).encode())
        .decode()
        .rstrip("="),
        "zosrk1-"
        + base64.urlsafe_b64encode(json.dumps({"v": 1, "s": "a"}).encode()).decode().rstrip("="),
        "zosrk1-"
        + base64.urlsafe_b64encode(
            json.dumps({"v": 1, "s": "a", "b": "b", "extra": 1}).encode()
        )
        .decode()
        .rstrip("="),
        "zosrk1-"
        + base64.urlsafe_b64encode(json.dumps({"v": 1, "s": "", "b": "b"}).encode())
        .decode()
        .rstrip("="),
        "zosrk1-"
        + base64.urlsafe_b64encode(json.dumps({"v": 1, "s": "has space", "b": "b"}).encode())
        .decode()
        .rstrip("="),
    ],
)
def test_decode_recovery_kit_rejects_malformed_inputs(bad_kit: str) -> None:
    with pytest.raises(ValueError):
        decode_recovery_kit(bad_kit)


def test_encode_recovery_kit_rejects_invalid_keys() -> None:
    with pytest.raises(ValueError):
        encode_recovery_kit(secret_key="", backup_key="valid-backup")
    with pytest.raises(ValueError):
        encode_recovery_kit(secret_key="valid-secret", backup_key="bad\nkey")
    with pytest.raises(ValueError):
        encode_recovery_kit(secret_key="bad key", backup_key="valid-backup")


def test_recovery_kit_show_refuses_non_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "ZOS_SECRET_KEY=secret-abc-123\nZOS_BACKUP_KEY=backup-xyz-456\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    monkeypatch.setattr(zos_cli, "_is_interactive_tty", lambda: False)

    res = runner.invoke(zos_cli.app, ["recovery-kit", "show", "--env-file", str(env_file)])
    assert res.exit_code == 2
    assert "interactive terminal" in res.output.lower()
    assert RECOVERY_KIT_PREFIX not in res.output
    assert "secret-abc-123" not in res.output
    assert "backup-xyz-456" not in res.output


def test_recovery_kit_show_tty_from_env_file_and_process_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "ZOS_SECRET_KEY=secret-from-file\nZOS_BACKUP_KEY=backup-from-file\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    monkeypatch.setattr(zos_cli, "_is_interactive_tty", lambda: True)

    res = runner.invoke(zos_cli.app, ["recovery-kit", "show", "--env-file", str(env_file)])
    assert res.exit_code == 0, res.output
    kit_lines = [line.strip() for line in res.output.splitlines() if line.startswith(RECOVERY_KIT_PREFIX)]
    assert len(kit_lines) == 1
    assert decode_recovery_kit(kit_lines[0]) == RecoveryKitKeys(
        secret_key="secret-from-file", backup_key="backup-from-file"
    )

    # Without --env-file and no .env in cwd, falls back to process environment (container exec case)
    monkeypatch.chdir(tmp_path / "empty_cwd" if (tmp_path / "empty_cwd").exists() else tmp_path)
    empty_dir = tmp_path / "empty_cwd"
    empty_dir.mkdir(exist_ok=True)
    monkeypatch.chdir(empty_dir)
    monkeypatch.setenv("ZOS_SECRET_KEY", "secret-from-env")
    monkeypatch.setenv("ZOS_BACKUP_KEY", "backup-from-env")
    res_env = runner.invoke(zos_cli.app, ["recovery-kit", "show"])
    assert res_env.exit_code == 0, res_env.output
    kit_lines_env = [
        line.strip() for line in res_env.output.splitlines() if line.startswith(RECOVERY_KIT_PREFIX)
    ]
    assert len(kit_lines_env) == 1
    assert decode_recovery_kit(kit_lines_env[0]) == RecoveryKitKeys(
        secret_key="secret-from-env", backup_key="backup-from-env"
    )

    # Missing key fails cleanly
    monkeypatch.delenv("ZOS_BACKUP_KEY", raising=False)
    res_missing = runner.invoke(zos_cli.app, ["recovery-kit", "show"])
    assert res_missing.exit_code == 2
    assert "ZOS_BACKUP_KEY" in res_missing.output


def test_recovery_kit_and_envfile_are_stdlib_only_for_installer(tmp_path: Path) -> None:
    """deploy/install.sh imports zos.recovery_kit and zos.envfile under host python3 without a venv."""
    import stat
    import subprocess
    import sys

    src_dir = Path(__file__).resolve().parents[2] / "src"
    env_file = tmp_path / ".env"
    env_file.write_text("POSTGRES_PASSWORD=keep-pg\n", encoding="utf-8")
    kit = encode_recovery_kit(secret_key="restored-secret-key", backup_key="restored-backup-key")

    res = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from pathlib import Path; "
                "from zos.envfile import read_env_file, update_env_file; "
                "from zos.recovery_kit import decode_recovery_kit; "
                "keys = decode_recovery_kit(sys.stdin.read()); "
                "update_env_file(Path(sys.argv[2]), {'ZOS_SECRET_KEY': (keys.secret_key, False), 'ZOS_BACKUP_KEY': (keys.backup_key, False)}); "
                "vals = read_env_file(Path(sys.argv[2])); "
                "assert vals['POSTGRES_PASSWORD'] == 'keep-pg'; "
                "assert vals['ZOS_SECRET_KEY'] == 'restored-secret-key'; "
                "assert vals['ZOS_BACKUP_KEY'] == 'restored-backup-key'"
            ),
            str(src_dir),
            str(env_file),
        ],
        input=kit,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
