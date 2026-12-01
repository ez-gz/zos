"""macOS LaunchAgent install, uninstall, and status listing for `zos-device`.

All paths derive from `home` (default `Path.home()`) and `launchctl` calls go
through an injectable runner so tests stay hermetic and never touch the live
macOS `~/Library/LaunchAgents` or `launchctl` domain.
"""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_LABEL_PREFIX = "dev.lowercaselabs.zos-device."
DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PLACEHOLDER_TOKEN = "REPLACE_WITH_ZOS_DEVICE_TOKEN"

LaunchctlRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


class AgentAlreadyLoadedError(RuntimeError):
    """Raised when installing a device whose LaunchAgent is already loaded without --force."""


@dataclass(frozen=True, slots=True)
class InstallResult:
    slug: str
    label: str
    plist_path: Path
    config_path: Path
    config_created: bool
    stdout_log: Path
    stderr_log: Path
    zos_device_bin: Path
    command: tuple[str, ...]
    loaded: bool
    bootstrap_cmd: str


@dataclass(frozen=True, slots=True)
class UninstallResult:
    slug: str
    label: str
    plist_path: Path
    plist_removed: bool
    config_path: Path | None
    config_removed: bool


@dataclass(frozen=True, slots=True)
class AgentStatus:
    label: str
    plist_path: Path
    config_path: str | None
    loaded: bool
    running: bool
    pid: int | None
    last_exit_status: int | None

    @property
    def state_label(self) -> str:
        if self.running and self.pid is not None:
            return f"running (pid={self.pid})"
        if self.loaded:
            if self.last_exit_status not in (None, 0):
                return f"loaded (last_exit={self.last_exit_status})"
            return "loaded"
        return "not loaded"


def default_launchctl_runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["launchctl", *argv],
        capture_output=True,
        text=True,
        check=False,
    )


def validate_slug(slug: str) -> str:
    cleaned = slug.strip()
    if cleaned == "zos":
        raise ValueError("Device slug 'zos' is reserved.")
    if not SLUG_RE.match(cleaned):
        raise ValueError(
            f"Invalid device slug {slug!r}: must match ^[a-z0-9][a-z0-9-]{{0,62}}$."
        )
    return cleaned


def validate_label(label: str) -> str:
    cleaned = label.strip()
    if not LABEL_RE.match(cleaned):
        raise ValueError(
            f"Invalid LaunchAgent label {label!r}: use letters, digits, '.', '-', '_' only."
        )
    return cleaned


def default_label_for_slug(slug: str) -> str:
    return f"{DEFAULT_LABEL_PREFIX}{validate_slug(slug)}"


def _resolve_paths(
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Path, Path]:
    eff_env = os.environ if env is None else env
    eff_home = (home or Path.home()).expanduser().resolve()
    launch_agents = (
        Path(eff_env["ZOS_DEVICE_LAUNCH_AGENTS"]).expanduser().resolve()
        if eff_env.get("ZOS_DEVICE_LAUNCH_AGENTS")
        else eff_home / "Library" / "LaunchAgents"
    )
    log_dir = (
        Path(eff_env["ZOS_DEVICE_LOG_DIR"]).expanduser().resolve()
        if eff_env.get("ZOS_DEVICE_LOG_DIR")
        else eff_home / "Library" / "Logs"
    )
    return eff_home, launch_agents, log_dir


def resolve_zos_device_bin(
    *,
    explicit: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve an absolute path to the `zos-device` executable."""
    eff_env = os.environ if env is None else env
    if explicit is not None:
        return Path(explicit).expanduser().absolute()
    if eff_env.get("ZOS_DEVICE_BIN"):
        return Path(eff_env["ZOS_DEVICE_BIN"]).expanduser().absolute()

    # Prefer the sibling console script inside the current Python venv.
    sibling = Path(sys.executable).parent / "zos-device"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling.absolute()

    found = shutil.which("zos-device", path=eff_env.get("PATH"))
    if found:
        return Path(found).absolute()

    raise ValueError(
        "Could not locate an absolute 'zos-device' executable. "
        "Install zos-device into a venv or pass ZOS_DEVICE_BIN."
    )


def resolve_command_executable(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Ensure command[0] is an absolute executable path so launchd never relies on interactive PATH."""
    if not command:
        raise ValueError("Missing stdio MCP server command after '--'.")
    eff_env = os.environ if env is None else env
    raw_exe = str(command[0]).strip()
    if not raw_exe:
        raise ValueError("Empty executable in stdio MCP server command.")

    if "/" in raw_exe or raw_exe.startswith("~"):
        resolved = Path(raw_exe).expanduser().resolve()
    else:
        search_path = eff_env.get("PATH", DEFAULT_PATH)
        found = shutil.which(raw_exe, path=search_path)
        if not found:
            raise ValueError(
                f"Executable {raw_exe!r} not found on PATH; pass an absolute path."
            )
        resolved = Path(found).resolve()

    return (str(resolved), *(str(arg) for arg in command[1:]))


def parse_env_pairs(pairs: Sequence[str]) -> dict[str, str]:
    """Parse repeatable KEY=VALUE pairs for LaunchAgent EnvironmentVariables."""
    result: dict[str, str] = {}
    for pair in pairs:
        if "=" not in pair:
            raise ValueError(f"Invalid --env {pair!r}: expected KEY=VALUE.")
        key, value = pair.split("=", 1)
        key = key.strip()
        if not ENV_KEY_RE.match(key):
            raise ValueError(f"Invalid environment variable name {key!r}.")
        result[key] = value
    return result


def parse_launchctl_list(stdout: str) -> dict[str, tuple[int | None, int | None]]:
    """Parse `launchctl list` tabular output into {label: (pid, last_exit_status)}."""
    entries: dict[str, tuple[int | None, int | None]] = {}
    for line in stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3 or parts[0] == "PID":
            continue
        pid_raw, status_raw, label = parts
        pid = int(pid_raw) if pid_raw.isdigit() else None
        status = int(status_raw) if status_raw.lstrip("-").isdigit() else None
        entries[label] = (pid, status)
    return entries


def _extract_config_from_plist(plist_data: Mapping[str, object]) -> str | None:
    argv = plist_data.get("ProgramArguments")
    if not isinstance(argv, list):
        return None
    str_argv = [str(x) for x in argv]
    # Stop before `--` so child server `--config` flags are not mistaken for bridge config.
    bridge_argv = str_argv[: str_argv.index("--")] if "--" in str_argv else str_argv
    for idx, arg in enumerate(bridge_argv):
        if arg == "--config" and idx + 1 < len(bridge_argv):
            return bridge_argv[idx + 1]
        if arg.startswith("--config="):
            return arg.split("=", 1)[1]
    return None


def _is_zos_device_plist(plist_path: Path, plist_data: Mapping[str, object]) -> bool:
    label = str(plist_data.get("Label", ""))
    if label.startswith(DEFAULT_LABEL_PREFIX) or plist_path.name.startswith(DEFAULT_LABEL_PREFIX):
        return True
    argv = plist_data.get("ProgramArguments")
    if isinstance(argv, list) and argv:
        first = str(argv[0])
        if Path(first).name == "zos-device":
            return True
    return False


def _current_uid() -> int:
    return os.getuid() if hasattr(os, "getuid") else 501


def _build_env_vars(resolved_cmd: Sequence[str], extra_env: Mapping[str, str]) -> dict[str, str]:
    env_vars = dict(extra_env)
    if "PATH" not in env_vars:
        exe_dir = str(Path(resolved_cmd[0]).parent)
        path_parts = [exe_dir, *DEFAULT_PATH.split(":")]
        deduped: list[str] = []
        for part in path_parts:
            if part and part not in deduped:
                deduped.append(part)
        env_vars["PATH"] = ":".join(deduped)
    return env_vars


def _write_placeholder_config(config_path: Path, slug: str) -> bool:
    """Create a 0600 TOML config with a placeholder token if absent. Returns True if created."""
    if config_path.exists():
        return False
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if config_path.parent.name == ".zos-device":
        os.chmod(config_path.parent, 0o700)
    template = (
        f"# ZOS device config for '{slug}' (keep permissions 0600).\n"
        "# Paste the WebSocket URL and one-time device token from ZOS\n"
        "# (/admin/modules -> 'Runs on your machine'). Never put tokens in plist --env.\n"
        'url = "wss://my-zos.exe.xyz/actuator"\n'
        f'token = "{PLACEHOLDER_TOKEN}"\n'
    )
    fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(template)
    finally:
        os.chmod(config_path, 0o600)
    return True


def install_agent(
    slug: str,
    command: Sequence[str],
    *,
    config_path: Path | None = None,
    label: str | None = None,
    working_dir: Path | None = None,
    env_pairs: Sequence[str] = (),
    load: bool = False,
    force: bool = False,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    zos_device_bin: str | Path | None = None,
    launchctl: LaunchctlRunner = default_launchctl_runner,
) -> InstallResult:
    """Write a LaunchAgent plist and (if absent) a 0600 placeholder config for a ZOS device."""
    clean_slug = validate_slug(slug)
    clean_label = validate_label(label) if label else default_label_for_slug(clean_slug)
    eff_home, launch_agents_dir, log_dir = _resolve_paths(home=home, env=env)
    abs_zos_device = resolve_zos_device_bin(explicit=zos_device_bin, env=env)
    abs_command = resolve_command_executable(command, env=env)
    extra_env = parse_env_pairs(env_pairs)

    target_config = (
        config_path.expanduser().resolve()
        if config_path is not None
        else (eff_home / ".zos-device" / f"{clean_slug}.toml").resolve()
    )
    target_workdir = working_dir.expanduser().resolve() if working_dir is not None else None
    plist_path = launch_agents_dir / f"{clean_label}.plist"
    stdout_log = log_dir / f"zos-device-{clean_slug}.out.log"
    stderr_log = log_dir / f"zos-device-{clean_slug}.err.log"

    # Enforce one-connection-per-token: refuse if an agent for this slug is already loaded.
    loaded_map = parse_launchctl_list(launchctl(["list"]).stdout)
    default_slug_label = default_label_for_slug(clean_slug)
    conflicting_labels = [
        lbl for lbl in dict.fromkeys((clean_label, default_slug_label)) if lbl in loaded_map
    ]
    if conflicting_labels and not force:
        joined = ", ".join(conflicting_labels)
        raise AgentAlreadyLoadedError(
            f"LaunchAgent already loaded for device '{clean_slug}' ({joined}). "
            "ZOS allows one active connection per device token; run "
            f"`zos-device uninstall {clean_slug}` first or pass `--force` to replace it."
        )

    launch_agents_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    config_created = _write_placeholder_config(target_config, clean_slug)

    plist_obj: dict[str, object] = {
        "Label": clean_label,
        "ProgramArguments": [
            str(abs_zos_device),
            "--config",
            str(target_config),
            "--label",
            clean_label,
            "--",
            *abs_command,
        ],
        "EnvironmentVariables": _build_env_vars(abs_command, extra_env),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "StandardOutPath": str(stdout_log),
        "StandardErrorPath": str(stderr_log),
    }
    if target_workdir is not None:
        plist_obj["WorkingDirectory"] = str(target_workdir)

    plist_bytes = plistlib.dumps(plist_obj, fmt=plistlib.FMT_XML, sort_keys=False)
    plist_path.write_bytes(plist_bytes)

    uid = _current_uid()
    bootstrap_cmd = f"launchctl bootstrap gui/{uid} {plist_path}"
    loaded = False
    if load:
        for old_label in conflicting_labels:
            launchctl(["bootout", f"gui/{uid}/{old_label}"])
        res = launchctl(["bootstrap", f"gui/{uid}", str(plist_path)])
        if res.returncode != 0:
            raise RuntimeError(
                f"launchctl bootstrap failed (exit {res.returncode}): {res.stderr.strip()}"
            )
        loaded = True

    return InstallResult(
        slug=clean_slug,
        label=clean_label,
        plist_path=plist_path,
        config_path=target_config,
        config_created=config_created,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        zos_device_bin=abs_zos_device,
        command=abs_command,
        loaded=loaded,
        bootstrap_cmd=bootstrap_cmd,
    )


def uninstall_agent(
    slug: str,
    *,
    label: str | None = None,
    purge: bool = False,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    launchctl: LaunchctlRunner = default_launchctl_runner,
) -> UninstallResult:
    """Boot out and remove a device LaunchAgent plist. Keeps config unless --purge."""
    clean_slug = validate_slug(slug)
    clean_label = validate_label(label) if label else default_label_for_slug(clean_slug)
    eff_home, launch_agents_dir, _ = _resolve_paths(home=home, env=env)
    plist_path = launch_agents_dir / f"{clean_label}.plist"

    discovered_config: Path | None = None
    if plist_path.is_file():
        try:
            plist_data = plistlib.loads(plist_path.read_bytes())
            cfg_str = _extract_config_from_plist(plist_data)
            if cfg_str:
                discovered_config = Path(cfg_str).expanduser()
        except Exception:
            discovered_config = None
    if discovered_config is None:
        discovered_config = eff_home / ".zos-device" / f"{clean_slug}.toml"

    uid = _current_uid()
    launchctl(["bootout", f"gui/{uid}/{clean_label}"])

    plist_removed = False
    if plist_path.exists():
        plist_path.unlink()
        plist_removed = True

    config_removed = False
    if purge and discovered_config.is_file():
        discovered_config.unlink()
        config_removed = True

    return UninstallResult(
        slug=clean_slug,
        label=clean_label,
        plist_path=plist_path,
        plist_removed=plist_removed,
        config_path=discovered_config if discovered_config.exists() or config_removed else None,
        config_removed=config_removed,
    )


def list_agents(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    launchctl: LaunchctlRunner = default_launchctl_runner,
) -> list[AgentStatus]:
    """List installed `zos-device` LaunchAgents and their launchctl loaded/running state."""
    _, launch_agents_dir, _ = _resolve_paths(home=home, env=env)
    if not launch_agents_dir.is_dir():
        return []

    loaded_map = parse_launchctl_list(launchctl(["list"]).stdout)
    results: list[AgentStatus] = []
    for plist_path in sorted(launch_agents_dir.glob("*.plist")):
        if not plist_path.is_file():
            continue
        try:
            plist_data = plistlib.loads(plist_path.read_bytes())
        except Exception:
            continue
        if not isinstance(plist_data, dict) or not _is_zos_device_plist(plist_path, plist_data):
            continue
        label = str(plist_data.get("Label") or plist_path.stem)
        config_path = _extract_config_from_plist(plist_data)
        if label in loaded_map:
            pid, exit_status = loaded_map[label]
            results.append(
                AgentStatus(
                    label=label,
                    plist_path=plist_path,
                    config_path=config_path,
                    loaded=True,
                    running=pid is not None,
                    pid=pid,
                    last_exit_status=exit_status,
                )
            )
        else:
            results.append(
                AgentStatus(
                    label=label,
                    plist_path=plist_path,
                    config_path=config_path,
                    loaded=False,
                    running=False,
                    pid=None,
                    last_exit_status=None,
                )
            )
    return results
