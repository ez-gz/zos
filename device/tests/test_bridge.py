"""Unit, robustness, and relay tests for the generic zos-device stdio-to-WebSocket bridge."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from http import HTTPStatus
from pathlib import Path

import pytest
import websockets

from zos_device.main import (
    BACKOFF_CAP_SECONDS,
    EXIT_CODE_AUTH_FAILURE,
    DeviceConfig,
    FatalAuthError,
    compute_backoff_delay,
    parse_args,
    run_forever,
    run_once,
)


def test_config_resolution_cli_toml_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Pure CLI with -- command
    cfg = parse_args(
        ["--url", "wss://my-zos.exe.xyz/actuator", "--token", "zos_a_123", "--", "echo", "hi"]
    )
    assert cfg.url == "wss://my-zos.exe.xyz/actuator"
    assert cfg.token == "zos_a_123"
    assert cfg.command == ("echo", "hi")

    # 2. TOML file with list command
    toml_path = tmp_path / "device.toml"
    toml_path.write_text(
        'url = "wss://my-zos.exe.xyz/actuator"\n'
        'token = "zos_a_toml"\n'
        'command = ["python3", "-m", "my_server"]\n',
        encoding="utf-8",
    )
    cfg2 = parse_args(["--config", str(toml_path)])
    assert cfg2.url == "wss://my-zos.exe.xyz/actuator"
    assert cfg2.token == "zos_a_toml"
    assert cfg2.command == ("python3", "-m", "my_server")

    # 3. TOML url/token + CLI -- command override (backwards compatible with legacy config.toml)
    legacy_toml = tmp_path / "legacy.toml"
    legacy_toml.write_text(
        'url = "ws://127.0.0.1:8787/actuator"\n'
        'token = "zos_a_legacy"\n',
        encoding="utf-8",
    )
    cfg3 = parse_args(["--config", str(legacy_toml), "--", "mac-mcp", "--config", str(legacy_toml)])
    assert cfg3.url == "ws://127.0.0.1:8787/actuator"
    assert cfg3.token == "zos_a_legacy"
    assert cfg3.command == ("mac-mcp", "--config", str(legacy_toml))

    # 4. Env var fallback
    monkeypatch.setenv("ZOS_DEVICE_URL", "wss://env.exe.xyz/actuator")
    monkeypatch.setenv("ZOS_DEVICE_TOKEN", "zos_a_env")
    cfg4 = parse_args(["--", "my-server"])
    assert cfg4.url == "wss://env.exe.xyz/actuator"
    assert cfg4.token == "zos_a_env"
    assert cfg4.command == ("my-server",)

    # 5. Missing command fails cleanly
    with pytest.raises(ValueError, match="command"):
        DeviceConfig.resolve(config_path=legacy_toml)


def test_backoff_exponential_jitter_and_cap() -> None:
    """Backoff grows exponentially, applies [0.75, 1.25] jitter, and caps at BACKOFF_CAP_SECONDS."""
    midpoint = lambda lo, hi: (lo + hi) / 2.0  # noqa: E731
    assert compute_backoff_delay(1, uniform=midpoint) == pytest.approx(1.0)
    assert compute_backoff_delay(2, uniform=midpoint) == pytest.approx(2.0)
    assert compute_backoff_delay(3, uniform=midpoint) == pytest.approx(4.0)
    assert compute_backoff_delay(4, uniform=midpoint) == pytest.approx(8.0)
    assert compute_backoff_delay(5, uniform=midpoint) == pytest.approx(16.0)
    assert compute_backoff_delay(6, uniform=midpoint) == pytest.approx(BACKOFF_CAP_SECONDS)
    assert compute_backoff_delay(10, uniform=midpoint) == pytest.approx(BACKOFF_CAP_SECONDS)

    for attempt in range(1, 10):
        lo_val = compute_backoff_delay(attempt, uniform=lambda lo, _hi: lo)
        hi_val = compute_backoff_delay(attempt, uniform=lambda _lo, hi: hi)
        base = min(BACKOFF_CAP_SECONDS, float(2 ** max(0, attempt - 1)))
        assert lo_val == pytest.approx(base * 0.75)
        assert hi_val == pytest.approx(base * 1.25)


async def test_run_once_relays_jsonrpc_between_ws_and_stdio(tmp_path: Path) -> None:
    """Bridge relays newline-delimited JSON-RPC between a WebSocket server and a child stdio process."""
    echo_script = tmp_path / "echo_stdio.py"
    echo_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    resp = {'jsonrpc': '2.0', 'id': msg.get('id'), 'result': {'echo': msg.get('method')}}\n"
        "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )

    seen_auth: list[str | None] = []
    received: list[dict] = []

    async def ws_handler(websocket: websockets.ServerConnection) -> None:
        seen_auth.append(websocket.request.headers.get("Authorization"))
        await websocket.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
        reply = await asyncio.wait_for(websocket.recv(), timeout=5.0)
        received.append(json.loads(reply))
        await websocket.close()

    async with websockets.serve(ws_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        await run_once(
            f"ws://127.0.0.1:{port}/actuator",
            "zos_a_testtok",
            [sys.executable, str(echo_script)],
        )

    assert seen_auth == ["Bearer zos_a_testtok"]
    assert received == [{"jsonrpc": "2.0", "id": 1, "result": {"echo": "tools/list"}}]


@pytest.mark.parametrize("status", [HTTPStatus.FORBIDDEN, HTTPStatus.UNAUTHORIZED])
async def test_fatal_http_auth_rejection_clean_stop_and_flag_exit_code(
    status: HTTPStatus, tmp_path: Path
) -> None:
    """HTTP 403/401 handshake rejection stops without retrying: exit 0 under launchd (non-TTY), exit 3 with flag."""
    attempts = 0

    async def reject_handshake(connection, request):  # type: ignore[no-untyped-def]
        nonlocal attempts
        attempts += 1
        return connection.respond(status, "Invalid or revoked actuator token\n")

    async def unused_handler(websocket: websockets.ServerConnection) -> None:
        await websocket.close()

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    secret_token = "zos_a_revoked_secret_999"
    cfg_file = tmp_path / "clock.toml"
    async with websockets.serve(
        unused_handler, "127.0.0.1", 0, process_request=reject_handshake
    ) as server:
        port = server.sockets[0].getsockname()[1]
        cfg_file.write_text(
            f'url = "ws://127.0.0.1:{port}/actuator"\ntoken = "{secret_token}"\n',
            encoding="utf-8",
        )
        cfg = DeviceConfig(
            url=f"ws://127.0.0.1:{port}/actuator",
            token=secret_token,
            command=(sys.executable, "-c", "pass"),
        )
        with pytest.raises(FatalAuthError) as exc_info:
            await run_forever(cfg, sleep=fake_sleep)
        assert exc_info.value.status_code == int(status)
        assert attempts == 1
        assert sleeps == []

        # 1. Non-TTY launchd mode (default): deliberate clean stop (exit 0) so KeepAlive {SuccessfulExit: false}
        #    does NOT restart the agent, with clear kickstart instruction and zero token leakage.
        proc_bg = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "zos_device",
            "--config",
            str(cfg_file),
            "--label",
            "dev.lowercaselabs.zos-device.clock",
            "--",
            sys.executable,
            "-c",
            "pass",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bg, stderr_bg = await asyncio.wait_for(proc_bg.communicate(), timeout=5.0)
        assert proc_bg.returncode == 0
        combined_bg = stdout_bg.decode() + stderr_bg.decode()
        assert secret_token not in combined_bg
        assert "token rejected by ZOS; stopped." in combined_bg
        assert str(cfg_file) in combined_bg
        assert "launchctl kickstart -k gui/" in combined_bg
        assert "/dev.lowercaselabs.zos-device.clock" in combined_bg

        # 2. Explicit --exit-code-on-auth-failure: exits with code 3 for scripts/CI.
        proc_fg = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "zos_device",
            "--url",
            cfg.url,
            "--token",
            secret_token,
            "--exit-code-on-auth-failure",
            "--",
            sys.executable,
            "-c",
            "pass",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_fg, stderr_fg = await asyncio.wait_for(proc_fg.communicate(), timeout=5.0)
        assert proc_fg.returncode == EXIT_CODE_AUTH_FAILURE
        combined_fg = stdout_fg.decode() + stderr_fg.decode()
        assert secret_token not in combined_fg
        assert "token rejected by ZOS; stopped." in combined_fg


def test_tty_stdout_exits_with_code_3_on_auth_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When stdout is a TTY (foreground terminal), fatal auth exits with code 3."""
    from zos_device import main as main_mod

    async def fail_auth(_cfg: DeviceConfig) -> None:
        raise FatalAuthError("rejected", status_code=403)

    monkeypatch.setattr(main_mod, "run_forever", fail_auth)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    with pytest.raises(SystemExit) as exc_info:
        main_mod.main(
            ["--url", "ws://127.0.0.1:9/actuator", "--token", "zos_a_tty", "--", "true"]
        )
    assert exc_info.value.code == EXIT_CODE_AUTH_FAILURE
    err = capsys.readouterr().err
    assert "token rejected by ZOS; stopped." in err
    assert "zos_a_tty" not in err


@pytest.mark.parametrize("close_code", [4001, 4401])
async def test_fatal_ws_close_code_exits_without_retry(close_code: int) -> None:
    """Server close codes 4001 (disabled/rotated/removed) and 4401 (invalid token) abort reconnect loop."""
    attempts = 0
    sleeps: list[float] = []

    async def closing_handler(websocket: websockets.ServerConnection) -> None:
        nonlocal attempts
        attempts += 1
        await websocket.close(code=close_code, reason="Device disabled or token revoked")

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async with websockets.serve(closing_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        cfg = DeviceConfig(
            url=f"ws://127.0.0.1:{port}/actuator",
            token="zos_a_live_then_disabled",
            command=(sys.executable, "-c", "import time; time.sleep(30)"),
        )
        with pytest.raises(FatalAuthError) as exc_info:
            await run_forever(cfg, sleep=fake_sleep)
        assert exc_info.value.close_code == close_code
        assert attempts == 1
        assert sleeps == []


async def test_transient_failures_use_capped_exponential_backoff() -> None:
    """Transient connection errors retry with exponential backoff capped at BACKOFF_CAP_SECONDS."""
    calls = 0
    sleeps: list[float] = []

    async def flaky_session(url: str, token: str, command: tuple[str, ...]) -> None:
        nonlocal calls
        calls += 1
        if calls <= 7:
            raise OSError("network unreachable")
        raise asyncio.CancelledError

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    cfg = DeviceConfig(url="ws://127.0.0.1:9/actuator", token="zos_a_ok", command=("true",))
    with pytest.raises(asyncio.CancelledError):
        await run_forever(
            cfg,
            run_session=flaky_session,
            sleep=record_sleep,
            uniform=lambda lo, hi: (lo + hi) / 2.0,
        )

    assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


async def test_sigterm_tears_down_child_process_cleanly(tmp_path: Path) -> None:
    """Sending SIGTERM to zos-device terminates its stdio child process cleanly (no orphans)."""
    pid_file = tmp_path / "child.pid"
    child_script = tmp_path / "sleep_child.py"
    child_script.write_text(
        f"import os, pathlib, sys, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        f"while True:\n"
        f"    time.sleep(0.2)\n",
        encoding="utf-8",
    )

    connected = asyncio.Event()

    async def hold_ws(websocket: websockets.ServerConnection) -> None:
        connected.set()
        try:
            async for _ in websocket:
                pass
        except websockets.ConnectionClosed:
            pass

    async with websockets.serve(hold_ws, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "zos_device",
            "--url",
            f"ws://127.0.0.1:{port}/actuator",
            "--token",
            "zos_a_sigterm",
            "--",
            sys.executable,
            str(child_script),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(connected.wait(), timeout=5.0)
            deadline = time.monotonic() + 5.0
            while not pid_file.exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert pid_file.exists(), "Child stdio server did not start"
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())

            # Send SIGTERM to zos-device and verify both parent and child exit cleanly.
            proc.send_signal(signal.SIGTERM)
            rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
            assert rc == 0

            # Give OS a brief moment to reap the child, then assert PID is gone.
            gone = False
            for _ in range(30):
                try:
                    os.kill(child_pid, 0)
                    await asyncio.sleep(0.05)
                except ProcessLookupError:
                    gone = True
                    break
            assert gone, f"Child process {child_pid} survived SIGTERM of zos-device"
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
