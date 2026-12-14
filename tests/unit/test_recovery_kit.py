"""Unit tests for ZOS recovery kit encoding, validation, and TTY-only CLI export."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from zos import cli as zos_cli
from zos.envfile import read_env_file
from zos.recovery_kit import (
    RECOVERY_KIT_PREFIX,
    RecoveryKitConflictError,
    RecoveryKitKeys,
    apply_recovery_kit_to_env,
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
    """deploy/install.sh's embedded --recovery-kit block runs under host python3 without a venv
    and handles fresh-host restore, no-op-on-same, and refuse-on-differ without printing values.
    """
    import os
    import re
    import stat
    import subprocess
    import sys

    zos_root = Path(__file__).resolve().parents[2]
    src_dir = zos_root / "src"
    install_sh = (zos_root / "deploy" / "install.sh").read_text(encoding="utf-8")
    m = re.search(
        r'RECOVERY_KIT_STATUS="\$\(printf "%s" "\$\{RAW_RECOVERY_KIT\}" \| PYTHONPATH="\$\{ZOS_DIR\}/src" python3 - "\$\{ENV_FILE\}" <<\'PY\'\n(.*?)\nPY\n',
        install_sh,
        re.DOTALL,
    )
    assert m is not None, "Could not locate --recovery-kit Python block in deploy/install.sh"
    installer_py = m.group(1)

    def _run_installer_block(env_file: Path, kit_text: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-S", "-c", installer_py, str(env_file)],
            input=kit_text,
            env={"PYTHONPATH": str(src_dir), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            capture_output=True,
            text=True,
            check=False,
        )

    secret_a = "restored-secret-key-alpha"
    backup_a = "restored-backup-key-alpha"
    secret_b = "different-secret-key-beta"
    backup_b = "different-backup-key-beta"
    kit_a = encode_recovery_kit(secret_key=secret_a, backup_key=backup_a)
    kit_diff_secret = encode_recovery_kit(secret_key=secret_b, backup_key=backup_a)
    kit_diff_backup = encode_recovery_kit(secret_key=secret_a, backup_key=backup_b)
    kit_diff_both = encode_recovery_kit(secret_key=secret_b, backup_key=backup_b)

    # 1. Fresh-host restore: .env has only non-key defaults (no ZOS_SECRET_KEY / ZOS_BACKUP_KEY yet)
    env_file = tmp_path / ".env"
    env_file.write_text("POSTGRES_PASSWORD=keep-pg\n", encoding="utf-8")
    r_fresh = _run_installer_block(env_file, kit_a)
    assert r_fresh.returncode == 0, r_fresh.stderr
    assert r_fresh.stdout == "restored"
    assert secret_a not in (r_fresh.stdout + r_fresh.stderr)
    assert backup_a not in (r_fresh.stdout + r_fresh.stderr)
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert read_env_file(env_file) == {
        "POSTGRES_PASSWORD": "keep-pg",
        "ZOS_SECRET_KEY": secret_a,
        "ZOS_BACKUP_KEY": backup_a,
    }

    # 2. Identical existing keys -> no-op (exit 0, file content untouched, no secrets printed)
    before_bytes = env_file.read_bytes()
    r_same = _run_installer_block(env_file, kit_a)
    assert r_same.returncode == 0, r_same.stderr
    assert r_same.stdout == "unchanged"
    assert env_file.read_bytes() == before_bytes
    assert secret_a not in (r_same.stdout + r_same.stderr)
    assert backup_a not in (r_same.stdout + r_same.stderr)

    # 3. Differing keys -> refuse with non-zero exit, preserve .env, never print any key value
    for bad_kit, expected_name in (
        (kit_diff_secret, "ZOS_SECRET_KEY"),
        (kit_diff_backup, "ZOS_BACKUP_KEY"),
        (kit_diff_both, "ZOS_SECRET_KEY and ZOS_BACKUP_KEY"),
    ):
        r_diff = _run_installer_block(env_file, bad_kit)
        assert r_diff.returncode == 2
        assert expected_name in r_diff.stderr
        assert "refusing to overwrite" in r_diff.stderr.lower()
        combined = r_diff.stdout + r_diff.stderr
        for leaked in (secret_a, backup_a, secret_b, backup_b, bad_kit):
            assert leaked not in combined
        assert env_file.read_bytes() == before_bytes


def test_apply_recovery_kit_fresh_brand_new_file_and_conflict_error(tmp_path: Path) -> None:
    """apply_recovery_kit_to_env handles brand-new missing .env, identical no-op, and conflicts."""
    import stat

    env_file = tmp_path / "fresh" / ".env"
    kit1 = encode_recovery_kit(secret_key="sec-one-111", backup_key="bak-one-111")
    kit2 = encode_recovery_kit(secret_key="sec-two-222", backup_key="bak-one-111")

    assert apply_recovery_kit_to_env(env_file, kit1) == "restored"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert read_env_file(env_file) == {
        "ZOS_SECRET_KEY": "sec-one-111",
        "ZOS_BACKUP_KEY": "bak-one-111",
    }

    assert apply_recovery_kit_to_env(env_file, kit1) == "unchanged"

    with pytest.raises(RecoveryKitConflictError) as exc_info:
        apply_recovery_kit_to_env(env_file, kit2)
    msg = str(exc_info.value)
    assert "ZOS_SECRET_KEY" in msg
    assert "sec-one-111" not in msg
    assert "sec-two-222" not in msg
    assert read_env_file(env_file)["ZOS_SECRET_KEY"] == "sec-one-111"
