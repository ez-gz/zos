"""Generic ZOS device bridge: relays any stdio MCP server over the /actuator WebSocket.

Usage:
    zos-device --url wss://my-zos.exe.xyz/actuator --token zos_a_... -- my-mcp-server --arg1
    zos-device --config ~/.zos-device/clock.toml [-- <command...>]
    zos-device install <slug> [--config PATH] [--label LABEL] [--load] [--force] -- <command...>
    zos-device uninstall <slug> [--label LABEL] [--purge]
    zos-device list
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import random
import shlex
import signal
import sys
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from zos_device.launchd import (
    AgentAlreadyLoadedError,
    LaunchctlRunner,
    default_launchctl_runner,
    install_agent,
    list_agents,
    uninstall_agent,
)

logger = logging.getLogger("zos_device")

# 16 MiB buffer limit for child stdout lines (default asyncio StreamReader limit is 64 KiB).
STDIO_LINE_LIMIT = 16 * 1024 * 1024
WS_MAX_SIZE = 16 * 1024 * 1024

# Backoff parameters for transient reconnects.
BACKOFF_CAP_SECONDS = 30.0
BACKOFF_JITTER_LOW = 0.75
BACKOFF_JITTER_HIGH = 1.25

# Server auth/authorization failure signals verified against `zos/src/zos/providers/actuator.py`:
# - Handshake rejection before `websocket.accept()` (`websocket.close(code=4401)`) surfaces as HTTP 403
#   in Uvicorn/Starlette (or HTTP 401 behind an edge/proxy).
# - Active session termination on token rotation, disable, or removal sends WS close code 4001;
#   missing/invalid token close sends 4401.
FATAL_HTTP_STATUSES = frozenset({401, 403})
FATAL_WS_CLOSE_CODES = frozenset({4001, 4401})
EXIT_CODE_AUTH_FAILURE = 3


class FatalAuthError(RuntimeError):
    """Raised when ZOS rejects the device token (revoked, unknown, or disabled)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        close_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.close_code = close_code


def compute_backoff_delay(
    attempt: int,
    *,
    cap_seconds: float = BACKOFF_CAP_SECONDS,
    jitter_low: float = BACKOFF_JITTER_LOW,
    jitter_high: float = BACKOFF_JITTER_HIGH,
    uniform: Callable[[float, float], float] = random.uniform,
) -> float:
    """Compute jittered exponential backoff delay in seconds with a hard cap."""
    base = min(cap_seconds, float(2 ** max(0, attempt - 1)))
    return min(cap_seconds * jitter_high, base * uniform(jitter_low, jitter_high))


@dataclass(frozen=True, slots=True)
class DeviceConfig:
    """Bridge connection parameters and stdio MCP server command."""

    url: str
    token: str
    command: tuple[str, ...]
    config_path: Path | None = None
    label: str | None = None
    exit_code_on_auth_failure: bool = False

    @classmethod
    def resolve(
        cls,
        *,
        config_path: Path | None = None,
        url: str | None = None,
        token: str | None = None,
        command: Sequence[str] | None = None,
        label: str | None = None,
        exit_code_on_auth_failure: bool = False,
    ) -> DeviceConfig:
        """Resolve config from TOML file, env vars, and CLI overrides (CLI wins)."""
        raw_toml: dict[str, object] = {}
        resolved_cfg: Path | None = None
        if config_path is not None:
            resolved_cfg = config_path.expanduser()
            raw_toml = tomllib.loads(resolved_cfg.read_text(encoding="utf-8"))

        final_url = (
            (url or "").strip()
            or str(raw_toml.get("url", "")).strip()
            or os.environ.get("ZOS_DEVICE_URL", "").strip()
        )
        final_token = (
            (token or "").strip()
            or str(raw_toml.get("token", "")).strip()
            or os.environ.get("ZOS_DEVICE_TOKEN", "").strip()
        )

        final_cmd: list[str]
        if command:
            final_cmd = [str(part) for part in command]
        else:
            raw_cmd = raw_toml.get("command")
            if isinstance(raw_cmd, list):
                final_cmd = [str(part) for part in raw_cmd if str(part)]
            elif isinstance(raw_cmd, str) and raw_cmd.strip():
                final_cmd = shlex.split(raw_cmd.strip())
            else:
                final_cmd = []

        if not final_url:
            raise ValueError("Missing ZOS actuator WebSocket URL (--url, config 'url', or ZOS_DEVICE_URL)")
        if not final_token:
            raise ValueError("Missing ZOS device token (--token, config 'token', or ZOS_DEVICE_TOKEN)")
        if not final_cmd:
            raise ValueError("Missing stdio MCP server command (-- <command...> or config 'command')")

        return cls(
            url=final_url,
            token=final_token,
            command=tuple(final_cmd),
            config_path=resolved_cfg,
            label=(label or "").strip() or None,
            exit_code_on_auth_failure=exit_code_on_auth_failure,
        )


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    """Gracefully stop child stdio MCP server (close stdin, SIGTERM, fallback SIGKILL)."""
    if proc.stdin is not None and not proc.stdin.is_closing():
        with contextlib.suppress(Exception):
            proc.stdin.close()
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except (TimeoutError, asyncio.CancelledError):
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)


def _normalize_ws_to_line(raw: str | bytes) -> bytes | None:
    """Convert an incoming WebSocket JSON-RPC message into a single newline-terminated UTF-8 line."""
    text = raw if isinstance(raw, str) else raw.decode("utf-8", errors="replace")
    stripped = text.strip()
    if not stripped:
        return None
    if "\n" in stripped or "\r" in stripped:
        stripped = json.dumps(json.loads(stripped), separators=(",", ":"), ensure_ascii=False)
    return (stripped + "\n").encode("utf-8")


def _fatal_close_error(exc: ConnectionClosed) -> FatalAuthError | None:
    rcvd = getattr(exc, "rcvd", None)
    code = getattr(rcvd, "code", None)
    if code in FATAL_WS_CLOSE_CODES:
        reason = getattr(rcvd, "reason", "") or "authentication or device authorization rejected"
        return FatalAuthError(
            f"ZOS rejected device connection (close code {code}: {reason}). "
            "Check or rotate your device token in the 0600 TOML config.",
            close_code=code,
        )
    return None


async def run_once(
    url: str,
    token: str,
    command: Sequence[str],
    *,
    ping_interval: float = 20.0,
    ping_timeout: float = 10.0,
) -> None:
    """Connect once to ZOS /actuator, spawn the stdio MCP server, and relay until either side ends."""
    try:
        ws_ctx = websockets.connect(
            url,
            additional_headers={"Authorization": f"Bearer {token}"},
            ping_interval=ping_interval,
            ping_timeout=ping_timeout,
            max_size=WS_MAX_SIZE,
        )
        ws = await ws_ctx.__aenter__()
    except InvalidStatus as exc:
        status = exc.response.status_code
        if status in FATAL_HTTP_STATUSES:
            raise FatalAuthError(
                f"ZOS rejected device handshake with HTTP {status} (invalid, revoked, or disabled token). "
                "Exiting without retry so launchd does not hammer the server.",
                status_code=status,
            ) from exc
        raise
    except ConnectionClosed as exc:
        fatal = _fatal_close_error(exc)
        if fatal is not None:
            raise fatal from exc
        raise

    proc: asyncio.subprocess.Process | None = None
    t_in: asyncio.Task[None] | None = None
    t_out: asyncio.Task[None] | None = None
    try:
        logger.info("Connected to ZOS device endpoint %s", url)
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=None,  # inherit bridge stderr for child diagnostics
            limit=STDIO_LINE_LIMIT,
        )
        assert proc.stdin is not None and proc.stdout is not None

        async def ws_to_stdio() -> None:
            async for raw_msg in ws:
                line = _normalize_ws_to_line(raw_msg)
                if line is None:
                    continue
                proc.stdin.write(line)
                await proc.stdin.drain()

        async def stdio_to_ws() -> None:
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                await ws.send(text)

        t_in = asyncio.create_task(ws_to_stdio(), name="zos-device-ws-to-stdio")
        t_out = asyncio.create_task(stdio_to_ws(), name="zos-device-stdio-to-ws")
        done, pending = await asyncio.wait(
            {t_in, t_out},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for task in done:
            exc = task.exception()
            if isinstance(exc, ConnectionClosed):
                fatal = _fatal_close_error(exc)
                if fatal is not None:
                    raise fatal from exc
            elif exc is not None:
                raise exc
    finally:
        for task in (t_in, t_out):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if proc is not None:
            await asyncio.shield(_terminate_process(proc))
        with contextlib.suppress(Exception):
            await ws_ctx.__aexit__(None, None, None)


async def run_forever(
    config: DeviceConfig,
    *,
    run_session: Callable[[str, str, Sequence[str]], asyncio.Future[None] | object] | None = None,
    sleep: Callable[[float], object] = asyncio.sleep,
    uniform: Callable[[float, float], float] = random.uniform,
) -> None:
    """Maintain persistent outbound connection to ZOS with jittered exponential backoff.

    Raises FatalAuthError immediately (never retries) when ZOS rejects the device token.
    """
    session_fn = run_once if run_session is None else run_session
    attempt = 0
    while True:
        started_at = asyncio.get_running_loop().time()
        try:
            await session_fn(config.url, config.token, config.command)
        except (asyncio.CancelledError, FatalAuthError):
            raise
        except Exception as exc:
            logger.warning("Device bridge connection lost: %s", exc)

        elapsed = asyncio.get_running_loop().time() - started_at
        attempt = 0 if elapsed > 10.0 else min(attempt + 1, 6)

        delay = compute_backoff_delay(attempt, uniform=uniform)
        logger.info("Reconnecting in %.2fs...", delay)
        await sleep(delay)


def parse_args(argv: Sequence[str] | None = None) -> DeviceConfig:
    """Parse bridge CLI arguments (`--url`, `--token`, `--config`, and `-- <command...>`)."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw_argv:
        sep = raw_argv.index("--")
        bridge_args = raw_argv[:sep]
        cmd_args = raw_argv[sep + 1 :]
    else:
        bridge_args = raw_argv
        cmd_args = []

    parser = argparse.ArgumentParser(
        prog="zos-device",
        description="Bridge any stdio MCP server to ZOS over the /actuator WebSocket.",
        epilog=(
            "Examples:\n"
            "  zos-device --config ~/.zos-device/clock.toml -- uvx mcp-server-time\n"
            "  zos-device install clock -- uvx mcp-server-time\n"
            "  zos-device list\n"
            "  zos-device uninstall clock"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--url", help="ZOS /actuator WebSocket URL (ws:// or wss://)")
    parser.add_argument("--token", help="ZOS device token (or set ZOS_DEVICE_TOKEN)")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional TOML config file defining url, token, and optionally command",
    )
    parser.add_argument(
        "--label",
        default=None,
        help="Optional LaunchAgent label (used in auth-failure restart instructions)",
    )
    parser.add_argument(
        "--exit-code-on-auth-failure",
        action="store_true",
        help="Exit with status 3 on fatal auth rejection even when stdout is not a TTY",
    )
    ns = parser.parse_args(bridge_args)
    return DeviceConfig.resolve(
        config_path=ns.config,
        url=ns.url,
        token=ns.token,
        command=cmd_args or None,
        label=ns.label,
        exit_code_on_auth_failure=ns.exit_code_on_auth_failure,
    )


def _run_install_cli(
    argv: Sequence[str],
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    launchctl: LaunchctlRunner = default_launchctl_runner,
) -> int:
    raw_argv = list(argv)
    if "--" in raw_argv:
        sep = raw_argv.index("--")
        opt_args = raw_argv[:sep]
        cmd_args = raw_argv[sep + 1 :]
    else:
        opt_args = raw_argv
        cmd_args = []

    parser = argparse.ArgumentParser(
        prog="zos-device install",
        description="Install a macOS LaunchAgent and placeholder 0600 config for a ZOS device.",
        epilog=(
            "Security: --env entries are stored in a world-readable LaunchAgent plist and must "
            "NEVER contain secrets or tokens; put device tokens only in the 0600 TOML config."
        ),
    )
    parser.add_argument("slug", help="Device slug (matches the slug added in ZOS /admin/modules)")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="TOML config path (default: ~/.zos-device/<slug>.toml, mode 0600)",
    )
    parser.add_argument(
        "--label",
        default=None,
        help="LaunchAgent label (default: dev.lowercaselabs.zos-device.<slug>)",
    )
    parser.add_argument(
        "--working-dir",
        type=Path,
        default=None,
        help="Optional WorkingDirectory for the LaunchAgent",
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Extra EnvironmentVariables entry in the plist (repeatable; NEVER pass secrets or tokens)",
    )
    parser.add_argument(
        "--load",
        action="store_true",
        help="Bootstrap the LaunchAgent via launchctl after writing the plist (off by default)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite/replace an existing loaded LaunchAgent for this slug",
    )
    ns = parser.parse_args(opt_args)
    try:
        res = install_agent(
            ns.slug,
            cmd_args,
            config_path=ns.config,
            label=ns.label,
            working_dir=ns.working_dir,
            env_pairs=ns.env,
            load=ns.load,
            force=ns.force,
            home=home,
            env=env,
            launchctl=launchctl,
        )
    except AgentAlreadyLoadedError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print(f"Installed LaunchAgent: {res.plist_path}")
    print(f"  Label:   {res.label}")
    if res.config_created:
        print(f"  Config:  {res.config_path} (created mode 0600 with placeholder token)")
    else:
        print(f"  Config:  {res.config_path} (existing file preserved)")
    print(f"  Logs:    {res.stdout_log}")
    print(f"           {res.stderr_log}")
    print("")
    uid = os.getuid() if hasattr(os, "getuid") else 501
    kickstart_cmd = f"launchctl kickstart -k gui/{uid}/{res.label}"
    print("Next steps:")
    print(f"  1. Add device '{res.slug}' in ZOS (/admin/modules -> 'Runs on your machine')")
    print(f"     and paste the url and one-time token into {res.config_path} (chmod 600).")
    if res.loaded:
        print(f"  2. LaunchAgent bootstrapped ({res.label}).")
        if res.config_created:
            print("     Because --load started the agent before a real token was pasted, it will")
            print("     stop cleanly when ZOS rejects the placeholder token. After pasting your")
            print("     token into the config file, start it with:")
            print(f"     {kickstart_cmd}")
    else:
        print("  2. Load the LaunchAgent:")
        print(f"     {res.bootstrap_cmd}")
        print("     (If you later update or rotate the token, restart with:")
        print(f"     {kickstart_cmd})")
    print("  3. macOS permissions (TCC / Full Disk Access): under launchd, TCC attaches to")
    print(f"     the LaunchAgent executable ({res.zos_device_bin}) and its children inherit it.")
    print("     If your MCP server needs Full Disk Access, grant it to that executable in")
    print("     System Settings -> Privacy & Security -> Full Disk Access.")
    print("  4. Optional: adopt in Daemons via:")
    print(f'     {{"name": "{res.slug}", "launchdLabel": "{res.label}"}}')
    return 0


def _run_uninstall_cli(
    argv: Sequence[str],
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    launchctl: LaunchctlRunner = default_launchctl_runner,
) -> int:
    parser = argparse.ArgumentParser(
        prog="zos-device uninstall",
        description="Boot out and remove a zos-device LaunchAgent plist (keeps config unless --purge).",
    )
    parser.add_argument("slug", help="Device slug")
    parser.add_argument(
        "--label",
        default=None,
        help="LaunchAgent label (default: dev.lowercaselabs.zos-device.<slug>)",
    )
    parser.add_argument(
        "--purge",
        action="store_true",
        help="Also delete the device's TOML config file",
    )
    ns = parser.parse_args(list(argv))
    try:
        res = uninstall_agent(
            ns.slug,
            label=ns.label,
            purge=ns.purge,
            home=home,
            env=env,
            launchctl=launchctl,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if res.plist_removed:
        print(f"Removed LaunchAgent: {res.plist_path} ({res.label})")
    else:
        print(f"No LaunchAgent plist found at {res.plist_path} (bootout attempted for {res.label})")
    if res.config_removed and res.config_path is not None:
        print(f"Purged config: {res.config_path}")
    elif res.config_path is not None:
        print(f"Kept config: {res.config_path} (pass --purge to remove)")
    return 0


def _run_list_cli(
    argv: Sequence[str],
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    launchctl: LaunchctlRunner = default_launchctl_runner,
) -> int:
    parser = argparse.ArgumentParser(
        prog="zos-device list",
        description="List installed zos-device LaunchAgents with label, config path, and state.",
    )
    parser.parse_args(list(argv))
    agents = list_agents(home=home, env=env, launchctl=launchctl)
    if not agents:
        print("No zos-device LaunchAgents installed.")
        return 0
    for agent in agents:
        cfg = agent.config_path or "-"
        print(f"{agent.label}\tstate={agent.state_label}\tconfig={cfg}")
    return 0


def _format_auth_stop_message(cfg: DeviceConfig) -> str:
    cfg_hint = str(cfg.config_path) if cfg.config_path is not None else "your config"
    if cfg.label:
        uid = os.getuid() if hasattr(os, "getuid") else 501
        return (
            f"token rejected by ZOS; stopped. Fix the token in {cfg_hint} then run: "
            f"launchctl kickstart -k gui/{uid}/{cfg.label}"
        )
    return f"token rejected by ZOS; stopped. Fix the token in {cfg_hint} and restart."


def main(
    argv: Sequence[str] | None = None,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    launchctl: LaunchctlRunner = default_launchctl_runner,
) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] in ("install", "uninstall", "list"):
        sub = raw_argv[0]
        rest = raw_argv[1:]
        if sub == "install":
            rc = _run_install_cli(rest, home=home, env=env, launchctl=launchctl)
        elif sub == "uninstall":
            rc = _run_uninstall_cli(rest, home=home, env=env, launchctl=launchctl)
        else:
            rc = _run_list_cli(rest, home=home, env=env, launchctl=launchctl)
        if rc != 0:
            sys.exit(rc)
        return

    logging.basicConfig(level=os.environ.get("ZOS_DEVICE_LOG_LEVEL", "INFO"))
    try:
        cfg = parse_args(raw_argv)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)

    async def _run() -> None:
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, lambda: task.cancel() if task else None)
        with contextlib.suppress(asyncio.CancelledError):
            await run_forever(cfg)

    try:
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(_run())
    except FatalAuthError:
        print(_format_auth_stop_message(cfg), file=sys.stderr)
        if cfg.exit_code_on_auth_failure or sys.stdout.isatty():
            sys.exit(EXIT_CODE_AUTH_FAILURE)
        sys.exit(0)


if __name__ == "__main__":
    main()
