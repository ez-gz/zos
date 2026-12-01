"""Hermetic unit & CLI tests for `zos-device install`, `uninstall`, and `list`."""

from __future__ import annotations

import os
import plistlib
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from zos_device.launchd import (
    PLACEHOLDER_TOKEN,
    install_agent,
    list_agents,
    uninstall_agent,
)
from zos_device.main import main


class FakeLaunchctl:
    """In-memory launchctl stub that never touches macOS launchd."""

    def __init__(self, initial: dict[str, tuple[int | None, int]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.loaded: dict[str, tuple[int | None, int]] = dict(initial or {})

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        args = [str(a) for a in argv]
        self.calls.append(args)
        if args == ["list"]:
            lines = ["PID\tStatus\tLabel"]
            for label, (pid, status) in sorted(self.loaded.items()):
                pid_s = str(pid) if pid is not None else "-"
                lines.append(f"{pid_s}\t{status}\t{label}")
            return subprocess.CompletedProcess(["launchctl", *args], 0, "\n".join(lines) + "\n", "")
        if args and args[0] == "bootstrap" and len(args) >= 3:
            plist_path = Path(args[2])
            data = plistlib.loads(plist_path.read_bytes())
            self.loaded[str(data["Label"])] = (4242, 0)
            return subprocess.CompletedProcess(["launchctl", *args], 0, "", "")
        if args and args[0] == "bootout" and len(args) >= 2:
            target = args[1]
            label = target.rsplit("/", 1)[-1]
            existed = self.loaded.pop(label, None) is not None
            return subprocess.CompletedProcess(["launchctl", *args], 0 if existed else 3, "", "")
        return subprocess.CompletedProcess(["launchctl", *args], 0, "", "")


def _make_stub_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_install_defaults_plist_placeholder_config_and_cli_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bin_dir = tmp_path / "bin"
    stub_bridge = _make_stub_exe(bin_dir / "zos-device")
    stub_uvx = _make_stub_exe(bin_dir / "uvx")
    fake_ctl = FakeLaunchctl()
    env = {"PATH": str(bin_dir), "ZOS_DEVICE_BIN": str(stub_bridge)}

    main(
        ["install", "clock", "--", "uvx", "mcp-server-time"],
        home=fake_home,
        env=env,
        launchctl=fake_ctl,
    )
    out = capsys.readouterr().out

    # Default LaunchAgent plist with absolute paths, KeepAlive={SuccessfulExit: False}, logs
    plist_path = fake_home / "Library" / "LaunchAgents" / "dev.lowercaselabs.zos-device.clock.plist"
    assert plist_path.is_file()
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["Label"] == "dev.lowercaselabs.zos-device.clock"
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["RunAtLoad"] is True

    expected_cfg = (fake_home / ".zos-device" / "clock.toml").resolve()
    argv = plist["ProgramArguments"]
    assert argv == [
        str(stub_bridge.absolute()),
        "--config",
        str(expected_cfg),
        "--label",
        "dev.lowercaselabs.zos-device.clock",
        "--",
        str(stub_uvx.resolve()),
        "mcp-server-time",
    ]
    assert all(os.path.isabs(p) for p in (argv[0], argv[2], argv[6]))
    assert plist["StandardOutPath"] == str((fake_home / "Library" / "Logs" / "zos-device-clock.out.log").resolve())
    assert plist["StandardErrorPath"] == str((fake_home / "Library" / "Logs" / "zos-device-clock.err.log").resolve())

    # 0600 placeholder config created, never prints any real token
    assert expected_cfg.is_file()
    assert stat.S_IMODE(expected_cfg.stat().st_mode) == 0o600
    assert stat.S_IMODE(expected_cfg.parent.stat().st_mode) == 0o700
    cfg_text = expected_cfg.read_text(encoding="utf-8")
    assert PLACEHOLDER_TOKEN in cfg_text

    # Did NOT call launchctl bootstrap (--load is off by default); only queried list.
    assert fake_ctl.calls == [["list"]]
    assert "launchctl bootstrap gui/" in out
    assert "launchctl kickstart -k gui/" in out
    assert "Full Disk Access" in out
    assert "launchdLabel" in out


def test_install_load_with_fresh_placeholder_prints_kickstart_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When --load runs before a real token is pasted, next steps explain clean stop + kickstart."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bin_dir = tmp_path / "bin"
    stub_bridge = _make_stub_exe(bin_dir / "zos-device")
    stub_cmd = _make_stub_exe(bin_dir / "my-mcp")
    fake_ctl = FakeLaunchctl()
    env = {"PATH": str(bin_dir), "ZOS_DEVICE_BIN": str(stub_bridge)}

    main(
        ["install", "clock", "--load", "--", str(stub_cmd)],
        home=fake_home,
        env=env,
        launchctl=fake_ctl,
    )
    out = capsys.readouterr().out
    assert "stop cleanly" in out
    assert "launchctl kickstart -k gui/" in out
    assert "/dev.lowercaselabs.zos-device.clock" in out


def test_install_preserves_existing_config_supports_flags_and_load(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bin_dir = tmp_path / "bin"
    stub_bridge = _make_stub_exe(bin_dir / "zos-device")
    stub_node = _make_stub_exe(bin_dir / "node")

    custom_cfg = tmp_path / "custom" / "web.toml"
    custom_cfg.parent.mkdir(parents=True)
    custom_cfg.write_text('url = "wss://my-zos.exe.xyz/actuator"\ntoken = "zos_a_existing"\n', encoding="utf-8")
    custom_cfg.chmod(0o600)
    workdir = tmp_path / "output"
    workdir.mkdir()

    fake_ctl = FakeLaunchctl()
    res = install_agent(
        "web",
        [str(stub_node), "/opt/fake/cli.js", "--no-webmcp"],
        config_path=custom_cfg,
        label="com.example.web",
        working_dir=workdir,
        env_pairs=["PLAYWRIGHT_BROWSERS_PATH=/tmp/browsers"],
        load=True,
        home=fake_home,
        env={"PATH": str(bin_dir), "ZOS_DEVICE_BIN": str(stub_bridge)},
        launchctl=fake_ctl,
    )

    assert res.config_created is False
    assert res.loaded is True
    assert "zos_a_existing" in custom_cfg.read_text(encoding="utf-8")
    plist = plistlib.loads(res.plist_path.read_bytes())
    assert plist["Label"] == "com.example.web"
    assert plist["WorkingDirectory"] == str(workdir.resolve())
    assert plist["EnvironmentVariables"]["PLAYWRIGHT_BROWSERS_PATH"] == "/tmp/browsers"
    assert any(c[0] == "bootstrap" for c in fake_ctl.calls)
    assert "com.example.web" in fake_ctl.loaded


def test_install_refuses_loaded_agent_without_force_and_replaces_with_force(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One-connection-per-token rule: refuse installing over a loaded agent unless --force."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bin_dir = tmp_path / "bin"
    stub_bridge = _make_stub_exe(bin_dir / "zos-device")
    stub_cmd = _make_stub_exe(bin_dir / "my-mcp")
    env = {"PATH": str(bin_dir), "ZOS_DEVICE_BIN": str(stub_bridge)}

    label = "dev.lowercaselabs.zos-device.clock"
    fake_ctl = FakeLaunchctl({label: (1234, 0)})

    # Without --force: exits non-zero and does NOT write plist or call bootstrap.
    with pytest.raises(SystemExit) as exc_info:
        main(["install", "clock", "--", str(stub_cmd)], home=fake_home, env=env, launchctl=fake_ctl)
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "already loaded" in err
    assert "--force" in err
    assert not (fake_home / "Library" / "LaunchAgents" / f"{label}.plist").exists()

    # With --force --load: boots out old agent, writes plist, bootstraps replacement.
    main(
        ["install", "clock", "--force", "--load", "--", str(stub_cmd)],
        home=fake_home,
        env=env,
        launchctl=fake_ctl,
    )
    assert any(c[0] == "bootout" and c[1].endswith(f"/{label}") for c in fake_ctl.calls)
    assert any(c[0] == "bootstrap" for c in fake_ctl.calls)
    assert (fake_home / "Library" / "LaunchAgents" / f"{label}.plist").is_file()


def test_uninstall_keeps_config_by_default_and_purges_with_flag(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bin_dir = tmp_path / "bin"
    stub_bridge = _make_stub_exe(bin_dir / "zos-device")
    stub_cmd = _make_stub_exe(bin_dir / "my-mcp")
    env = {"PATH": str(bin_dir), "ZOS_DEVICE_BIN": str(stub_bridge)}
    fake_ctl = FakeLaunchctl()

    installed = install_agent("clock", [str(stub_cmd)], load=True, home=fake_home, env=env, launchctl=fake_ctl)
    assert installed.plist_path.is_file()
    assert installed.config_path.is_file()

    # Default uninstall: boots out + removes plist, keeps config.
    res1 = uninstall_agent("clock", home=fake_home, env=env, launchctl=fake_ctl)
    assert res1.plist_removed is True
    assert res1.config_removed is False
    assert not installed.plist_path.exists()
    assert installed.config_path.is_file()
    assert installed.label not in fake_ctl.loaded

    # Re-install and uninstall --purge: deletes config too.
    install_agent("clock", [str(stub_cmd)], home=fake_home, env=env, launchctl=fake_ctl)
    res2 = uninstall_agent("clock", purge=True, home=fake_home, env=env, launchctl=fake_ctl)
    assert res2.plist_removed is True
    assert res2.config_removed is True
    assert not installed.config_path.exists()


def test_list_reports_states_and_never_reads_or_prints_config_contents(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bin_dir = tmp_path / "bin"
    stub_bridge = _make_stub_exe(bin_dir / "zos-device")
    stub_cmd = _make_stub_exe(bin_dir / "my-mcp")
    env = {"PATH": str(bin_dir), "ZOS_DEVICE_BIN": str(stub_bridge)}

    fake_ctl = FakeLaunchctl()
    r_clock = install_agent("clock", [str(stub_cmd)], load=True, home=fake_home, env=env, launchctl=fake_ctl)
    r_web = install_agent("web", [str(stub_cmd)], load=False, home=fake_home, env=env, launchctl=fake_ctl)

    # Plant a distinctive secret token in both config files and make one unreadable to prove list never reads it.
    secret_marker = "zos_a_MUST_NEVER_APPEAR_IN_LIST_OUTPUT"
    r_clock.config_path.write_text(f'url = "wss://my-zos.exe.xyz/actuator"\ntoken = "{secret_marker}"\n', encoding="utf-8")
    r_web.config_path.chmod(0o000)
    try:
        # Also drop an unrelated plist to verify it is ignored.
        unrelated = fake_home / "Library" / "LaunchAgents" / "com.other.unrelated.plist"
        unrelated.write_bytes(plistlib.dumps({"Label": "com.other.unrelated", "ProgramArguments": ["/bin/true"]}))

        agents = list_agents(home=fake_home, env=env, launchctl=fake_ctl)
        by_label = {a.label: a for a in agents}
        assert set(by_label) == {r_clock.label, r_web.label}
        assert by_label[r_clock.label].running is True
        assert by_label[r_clock.label].pid == 4242
        assert by_label[r_web.label].loaded is False

        main(["list"], home=fake_home, env=env, launchctl=fake_ctl)
        out = capsys.readouterr().out
        assert r_clock.label in out and "running (pid=4242)" in out
        assert r_web.label in out and "not loaded" in out
        assert "com.other.unrelated" not in out
        assert secret_marker not in out
    finally:
        r_web.config_path.chmod(0o600)


def test_install_validation_and_env_secret_warning_in_help(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bin_dir = tmp_path / "bin"
    stub_bridge = _make_stub_exe(bin_dir / "zos-device")
    stub_cmd = _make_stub_exe(bin_dir / "my-mcp")
    env = {"PATH": str(bin_dir), "ZOS_DEVICE_BIN": str(stub_bridge)}
    fake_ctl = FakeLaunchctl()

    with pytest.raises(SystemExit) as help_exc:
        main(["install", "--help"], home=fake_home, env=env, launchctl=fake_ctl)
    assert help_exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "NEVER" in help_out and "world-readable" in help_out

    for bad_args in (
        ["install", "zos", "--", str(stub_cmd)],
        ["install", "BAD_SLUG", "--", str(stub_cmd)],
        ["install", "clock", "--env", "NO_EQUALS", "--", str(stub_cmd)],
        ["install", "clock", "--", "definitely-nonexistent-binary-xyz"],
    ):
        with pytest.raises(SystemExit) as exc:
            main(bad_args, home=fake_home, env=env, launchctl=fake_ctl)
        assert exc.value.code == 2
