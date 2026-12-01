#!/usr/bin/env bash
set -euo pipefail

# Thin wrapper to install the ZOS Web browser device (`zos-device` + pinned `@playwright/mcp` +
# Playwright's bundled Chromium) into ~/.zos-web and register its LaunchAgent via `zos-device install`.
# Completely isolated from `~/.mac-mcp` (and other local devices) and from personal Chrome/Safari profiles.
#
# Options:
#   --node <path>    Explicit Node.js (>=20) binary path (otherwise auto-detected incl. nvm)
#   --headless       Configure Playwright MCP to launch headless (default: headed)
#   --label <label>  Override LaunchAgent label (default: dev.lowercaselabs.zos-device.web)
#   --force          Replace an already-loaded LaunchAgent for slug `web`
#   -h, --help       Show usage

NODE_BIN_ARG="${ZOS_WEB_NODE_BIN:-}"
HEADLESS=false
LABEL="dev.lowercaselabs.zos-device.web"
FORCE_FLAG=()

usage() {
  cat <<'EOF'
Usage: install-web.sh [--node <path>] [--headless] [--label <label>] [--force]

Installs the ZOS `web` browser device into ~/.zos-web using `zos-device install`:
  - Dedicated venv with `zos-device` (never touches ~/.mac-mcp or other device dirs)
  - Pinned `@playwright/mcp` (version from devices/web/VERSION)
  - Playwright bundled Chromium in ~/.zos-web/browsers
  - Isolated persistent browser profile in ~/.zos-web/profile
  - LaunchAgent ~/Library/LaunchAgents/dev.lowercaselabs.zos-device.web.plist
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --node)
      if [ "$#" -lt 2 ]; then
        echo "Error: --node requires a path argument" >&2
        exit 2
      fi
      NODE_BIN_ARG="$2"
      shift 2
      ;;
    --headless)
      HEADLESS=true
      shift 1
      ;;
    --label)
      if [ "$#" -lt 2 ]; then
        echo "Error: --label requires a label argument" >&2
        exit 2
      fi
      LABEL="$2"
      shift 2
      ;;
    --force)
      FORCE_FLAG=(--force)
      shift 1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown option '$1'" >&2
      usage >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ZOS_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
DEVICE_SRC="${ZOS_ROOT}/device"
WEB_DIR="${ZOS_ROOT}/devices/web"
VERSION_FILE="${WEB_DIR}/VERSION"

INSTALL_DIR="${ZOS_WEB_INSTALL_DIR:-${HOME}/.zos-web}"
LAUNCH_AGENTS="${ZOS_WEB_LAUNCH_AGENTS:-${HOME}/Library/LaunchAgents}"
LOG_DIR="${ZOS_WEB_LOG_DIR:-${HOME}/Library/Logs}"
SKIP_INSTALL="${ZOS_WEB_SKIP_INSTALL:-0}"
MIN_NODE_MAJOR=20

if [ ! -f "${VERSION_FILE}" ]; then
  echo "Error: missing version pin file: ${VERSION_FILE}" >&2
  exit 1
fi
PLAYWRIGHT_MCP_VERSION="$(tr -d '[:space:]' < "${VERSION_FILE}")"
if [ -z "${PLAYWRIGHT_MCP_VERSION}" ]; then
  echo "Error: empty version in ${VERSION_FILE}" >&2
  exit 1
fi

resolve_realpath() {
  python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"
}

resolve_node() {
  if [ -n "${NODE_BIN_ARG}" ]; then
    if [ ! -x "${NODE_BIN_ARG}" ]; then
      echo "Error: specified --node binary is not executable: ${NODE_BIN_ARG}" >&2
      exit 1
    fi
    resolve_realpath "${NODE_BIN_ARG}"
    return 0
  fi

  local found=""
  if found="$(command -v node 2>/dev/null || true)" && [ -n "${found}" ] && [ -x "${found}" ]; then
    resolve_realpath "${found}"
    return 0
  fi

  # Fall back to nvm (launchd and non-interactive shells don't source nvm) and Homebrew.
  local nvm_dir="${NVM_DIR:-${HOME}/.nvm}"
  local best=""
  if [ -d "${nvm_dir}/versions/node" ]; then
    best="$(python3 - "${nvm_dir}/versions/node" <<'PY'
import os, re, sys
root = sys.argv[1]
candidates = []
for name in os.listdir(root):
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", name)
    bin_path = os.path.join(root, name, "bin", "node")
    if m and os.access(bin_path, os.X_OK):
        candidates.append((tuple(int(x) for x in m.groups()), bin_path))
if candidates:
    candidates.sort()
    print(candidates[-1][1], end="")
PY
)"
    if [ -n "${best}" ]; then
      resolve_realpath "${best}"
      return 0
    fi
  fi

  for candidate in /opt/homebrew/bin/node /usr/local/bin/node; do
    if [ -x "${candidate}" ]; then
      resolve_realpath "${candidate}"
      return 0
    fi
  done

  echo "Error: Node.js >= ${MIN_NODE_MAJOR} is required but 'node' was not found on PATH, in nvm, or in Homebrew." >&2
  echo "Install Node.js >= ${MIN_NODE_MAJOR} (e.g. 'brew install node' or 'nvm install 22') or pass --node /path/to/node." >&2
  exit 1
}

NODE_BIN="$(resolve_node)"
NODE_DIR="$(dirname "${NODE_BIN}")"
NODE_VERSION="$("${NODE_BIN}" -v 2>/dev/null || true)"
NODE_MAJOR="$(printf "%s" "${NODE_VERSION}" | sed -E 's/^v?([0-9]+).*/\1/')"
if ! printf "%s" "${NODE_MAJOR}" | grep -Eq '^[0-9]+$' || [ "${NODE_MAJOR}" -lt "${MIN_NODE_MAJOR}" ]; then
  echo "Error: Node.js >= ${MIN_NODE_MAJOR} is required by @playwright/mcp@${PLAYWRIGHT_MCP_VERSION}; found '${NODE_VERSION:-unknown}' at ${NODE_BIN}." >&2
  exit 1
fi

NPM_BIN=""
if [ -x "${NODE_DIR}/npm" ]; then
  NPM_BIN="${NODE_DIR}/npm"
elif NPM_BIN="$(command -v npm 2>/dev/null || true)" && [ -n "${NPM_BIN}" ]; then
  :
elif [ "${SKIP_INSTALL}" != "1" ]; then
  echo "Error: npm was not found next to ${NODE_BIN} or on PATH." >&2
  exit 1
fi

echo "==> Installing ZOS web device (@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}) into ${INSTALL_DIR}"
echo "    Node.js: ${NODE_VERSION} (${NODE_BIN})"

mkdir -p "${INSTALL_DIR}" "${INSTALL_DIR}/profile" "${INSTALL_DIR}/output" "${INSTALL_DIR}/browsers" "${LAUNCH_AGENTS}" "${LOG_DIR}"
chmod 700 "${INSTALL_DIR}/profile" "${INSTALL_DIR}/output"

if [ "${SKIP_INSTALL}" != "1" ]; then
  if ! command -v uv >/dev/null 2>&1; then
    echo "Error: uv is required. Install via: brew install uv" >&2
    exit 1
  fi

  echo "==> Installing zos-device into ${INSTALL_DIR}/venv"
  uv venv --python 3.12 "${INSTALL_DIR}/venv" --allow-existing
  uv pip install --python "${INSTALL_DIR}/venv/bin/python" --upgrade "${DEVICE_SRC}"

  echo "==> Installing @playwright/mcp@${PLAYWRIGHT_MCP_VERSION} into ${INSTALL_DIR}"
  PATH="${NODE_DIR}:${PATH}" "${NPM_BIN}" install \
    --prefix "${INSTALL_DIR}" \
    --no-audit \
    --no-fund \
    --save-exact \
    "@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}"

  echo "==> Installing Playwright bundled Chromium into ${INSTALL_DIR}/browsers"
  PLAYWRIGHT_BROWSERS_PATH="${INSTALL_DIR}/browsers" \
    "${NODE_BIN}" "${INSTALL_DIR}/node_modules/@playwright/mcp/cli.js" install-browser chromium
fi

if [ ! -f "${INSTALL_DIR}/playwright-mcp.json" ]; then
  cat > "${INSTALL_DIR}/playwright-mcp.json" <<EOF
{
  "browser": {
    "launchOptions": {
      "headless": ${HEADLESS}
    }
  },
  "allowUnrestrictedFileAccess": false
}
EOF
  chmod 600 "${INSTALL_DIR}/playwright-mcp.json"
  echo "==> Created ${INSTALL_DIR}/playwright-mcp.json (headless=${HEADLESS})"
fi

# Delegate LaunchAgent + 0600 config.toml creation to `zos-device install web`.
INSTALL_ARGS=(
  install web
  --label "${LABEL}"
  --config "${INSTALL_DIR}/config.toml"
  --working-dir "${INSTALL_DIR}/output"
  --env "PLAYWRIGHT_BROWSERS_PATH=${INSTALL_DIR}/browsers"
  --env "PATH=${NODE_DIR}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
)
if [ "${#FORCE_FLAG[@]}" -gt 0 ]; then
  INSTALL_ARGS+=("${FORCE_FLAG[@]}")
fi
INSTALL_ARGS+=(
  --
  "${NODE_BIN}"
  "${INSTALL_DIR}/node_modules/@playwright/mcp/cli.js"
  --browser chromium
  --user-data-dir "${INSTALL_DIR}/profile"
  --output-dir "${INSTALL_DIR}/output"
  --no-webmcp
  --ignore-roots
  --config "${INSTALL_DIR}/playwright-mcp.json"
)

if [ "${SKIP_INSTALL}" = "1" ]; then
  ZOS_DEVICE_LAUNCH_AGENTS="${LAUNCH_AGENTS}" \
  ZOS_DEVICE_LOG_DIR="${LOG_DIR}" \
  ZOS_DEVICE_BIN="${INSTALL_DIR}/venv/bin/zos-device" \
  PYTHONPATH="${DEVICE_SRC}/src${PYTHONPATH:+:${PYTHONPATH}}" \
    "${ZOS_WEB_PYTHON:-python3}" -m zos_device "${INSTALL_ARGS[@]}"
else
  ZOS_DEVICE_LAUNCH_AGENTS="${LAUNCH_AGENTS}" \
  ZOS_DEVICE_LOG_DIR="${LOG_DIR}" \
  ZOS_DEVICE_BIN="${INSTALL_DIR}/venv/bin/zos-device" \
    "${INSTALL_DIR}/venv/bin/zos-device" "${INSTALL_ARGS[@]}"
fi

echo ""
echo "==> Browser isolation layout:"
echo "    - Profile dir:  ${INSTALL_DIR}/profile (isolated from personal Chrome/Safari)"
echo "    - Browsers dir: ${INSTALL_DIR}/browsers (Playwright bundled Chromium)"
echo "    - Output dir:   ${INSTALL_DIR}/output (local file access root)"
echo "    - Headed by default; switch to headless in ${INSTALL_DIR}/playwright-mcp.json and kickstart ${LABEL}."
echo "    - Register device slug 'web' on your ZOS host (zos device add web) if not already added."

LEGACY_WEB_PLIST="${LAUNCH_AGENTS}/com.zos.web.plist"
if [ -e "${LEGACY_WEB_PLIST}" ] && [ "${LABEL}" != "com.zos.web" ]; then
  echo ""
  echo "==> Optional migration note: existing com.zos.web LaunchAgent detected at ${LEGACY_WEB_PLIST}."
  echo "    com.zos.web keeps working as-is and was NOT modified. To switch to ${LABEL}:"
  echo "      launchctl bootout gui/$(id -u)/com.zos.web || true"
  echo "      rm -f ${LEGACY_WEB_PLIST}"
  echo "      launchctl bootstrap gui/$(id -u) ${LAUNCH_AGENTS}/${LABEL}.plist"
fi
