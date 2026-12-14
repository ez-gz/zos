"""Unit tests for owner passphrase reset, `.env` atomic updates, and session invalidation."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from typer.testing import CliRunner

from zos import cli as zos_cli
from zos.envfile import read_env_file, update_env_file
from zos.web.admin_auth import AdminSessionManager, derive_session_signing_key


def test_derive_session_signing_key_changes_when_passphrase_hash_changes() -> None:
    secret_key = "same-vault-secret-key"
    hash_v1 = PasswordHasher().hash("first-passphrase")
    hash_v2 = PasswordHasher().hash("second-passphrase")
    hash_v1_rehashed = PasswordHasher().hash("first-passphrase")

    key_v1 = derive_session_signing_key(secret_key=secret_key, owner_password_hash=hash_v1)
    key_v2 = derive_session_signing_key(secret_key=secret_key, owner_password_hash=hash_v2)
    key_v1_rehashed = derive_session_signing_key(
        secret_key=secret_key, owner_password_hash=hash_v1_rehashed
    )

    assert key_v1 != key_v2
    assert key_v1 != key_v1_rehashed

    mgr_v1 = AdminSessionManager(signing_key=key_v1, secure_cookie=False)
    mgr_v2 = AdminSessionManager(signing_key=key_v2, secure_cookie=False)

    _, token = mgr_v1.create_session()
    assert mgr_v1.verify(token) is not None
    # Session issued before passphrase reset is rejected after reset
    assert mgr_v2.verify(token) is None


def test_update_env_file_atomic_preserves_lines_and_mode_0600(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# ZOS secrets\n"
        "POSTGRES_PASSWORD=pg-secret\n"
        "ZOS_SECRET_KEY=vault-secret\n"
        "ZOS_OWNER_PASSWORD_HASH='$argon2id$old'\n",
        encoding="utf-8",
    )
    env_file.chmod(0o644)

    update_env_file(
        env_file,
        {
            "ZOS_OWNER_PASSWORD_HASH": ("$argon2id$v=19$new$hash", True),
            "ZOS_BACKUP_KEY": ("backup-secret", False),
        },
    )

    mode = stat.S_IMODE(env_file.stat().st_mode)
    assert mode == 0o600
    text = env_file.read_text(encoding="utf-8")
    assert "# ZOS secrets" in text
    assert "POSTGRES_PASSWORD=pg-secret" in text
    assert "ZOS_SECRET_KEY=vault-secret" in text
    assert "ZOS_OWNER_PASSWORD_HASH='$argon2id$v=19$new$hash'" in text
    assert "ZOS_BACKUP_KEY=backup-secret" in text

    parsed = read_env_file(env_file)
    assert parsed["ZOS_OWNER_PASSWORD_HASH"] == "$argon2id$v=19$new$hash"
    assert parsed["ZOS_BACKUP_KEY"] == "backup-secret"


def test_owner_set_passphrase_refuses_non_tty_and_has_no_password_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("ZOS_SECRET_KEY=keep-me\n", encoding="utf-8")
    runner = CliRunner()

    # Non-TTY is rejected before prompting
    monkeypatch.setattr(zos_cli, "_is_interactive_tty", lambda: False)
    res = runner.invoke(zos_cli.app, ["owner", "set-passphrase", "--env-file", str(env_file)])
    assert res.exit_code == 2
    assert "interactive terminal" in res.output.lower()
    assert env_file.read_text(encoding="utf-8") == "ZOS_SECRET_KEY=keep-me\n"

    # Passing --password on argv is not accepted
    res_argv = runner.invoke(
        zos_cli.app,
        ["owner", "set-passphrase", "--env-file", str(env_file), "--password", "leak"],
    )
    assert res_argv.exit_code == 2


def test_owner_set_passphrase_interactive_updates_env_and_never_prints_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("ZOS_SECRET_KEY=keep-me\nZOS_BACKUP_KEY=keep-backup\n", encoding="utf-8")
    runner = CliRunner()
    monkeypatch.setattr(zos_cli, "_is_interactive_tty", lambda: True)

    # Mismatch rejected
    prompts = iter(["alpha-secret", "beta-secret"])
    monkeypatch.setattr(zos_cli, "_prompt_hidden", lambda _p: next(prompts))
    res_mismatch = runner.invoke(
        zos_cli.app, ["owner", "set-passphrase", "--env-file", str(env_file)]
    )
    assert res_mismatch.exit_code == 2
    assert "did not match" in res_mismatch.output.lower()

    # Empty rejected
    prompts = iter([""])
    monkeypatch.setattr(zos_cli, "_prompt_hidden", lambda _p: next(prompts))
    res_empty = runner.invoke(
        zos_cli.app, ["owner", "set-passphrase", "--env-file", str(env_file)]
    )
    assert res_empty.exit_code == 2
    assert "cannot be empty" in res_empty.output.lower()

    # Valid passphrase hashes into .env with 0600, preserves other keys, prints no secrets
    new_pw = "correct-horse-battery-staple-99"
    prompts = iter([new_pw, new_pw])
    monkeypatch.setattr(zos_cli, "_prompt_hidden", lambda _p: next(prompts))
    res_ok = runner.invoke(
        zos_cli.app, ["owner", "set-passphrase", "--env-file", str(env_file)]
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert new_pw not in res_ok.output
    assert "$argon2id$" not in res_ok.output
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    parsed = read_env_file(env_file)
    assert parsed["ZOS_SECRET_KEY"] == "keep-me"
    assert parsed["ZOS_BACKUP_KEY"] == "keep-backup"
    assert parsed["ZOS_OWNER_PASSWORD_HASH"].startswith("$argon2id$")
    assert PasswordHasher().verify(parsed["ZOS_OWNER_PASSWORD_HASH"], new_pw)
