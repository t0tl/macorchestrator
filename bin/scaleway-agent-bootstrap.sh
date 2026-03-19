#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="__REPO_DIR__"
WORKER_ENV_FILE="__WORKER_ENV_FILE__"
REPO_URL="__REPO_URL__"
REPO_REF="__REPO_REF__"

NODE_ID="__NODE_ID__"
NODE_PROVIDER="__NODE_PROVIDER__"
NODE_REGION="__NODE_REGION__"
NODE_ZONE="__NODE_ZONE__"
CONTROLLER_URL="__CONTROLLER_URL__"
NODE_SECRET="__AGENT_SECRET__"
AGENT_CONFIG_B64="__AGENT_CONFIG_B64__"
LOG_FILE="__LOG_FILE__"
PLIST_LABEL="__PLIST_LABEL__"

AGENT_CONFIG_PATH="${REPO_DIR}/config/node-agent.generated.json"
mkdir -p "${REPO_DIR}/config"
mkdir -p "$(dirname "${LOG_FILE}")"

if [[ ! -d "${REPO_DIR}" ]]; then
  mkdir -p "${REPO_DIR}"
fi

if [[ -d "${REPO_DIR}/src" && -z "$(ls -A "${REPO_DIR}")" ]]; then
  :
elif [[ ! -d "${REPO_DIR}/src" && -n "${REPO_URL}" && -n "$(command -v git || true)" ]]; then
  git clone "${REPO_URL}" "${REPO_DIR}"
fi

if [[ -n "${REPO_REF}" ]] && [[ -d "${REPO_DIR}/.git" ]]; then
  (cd "${REPO_DIR}" && git fetch --all --prune && git checkout "${REPO_REF}")
fi

if [[ -f "${WORKER_ENV_FILE}" ]]; then
  cp "${WORKER_ENV_FILE}" "${WORKER_ENV_FILE}.base-orchestrator"
elif [[ -f "${REPO_DIR}/config/worker.env" ]]; then
  cp "${REPO_DIR}/config/worker.env" "${WORKER_ENV_FILE}"
elif [[ -f "${REPO_DIR}/config/worker.env.example" ]]; then
  cp "${REPO_DIR}/config/worker.env.example" "${WORKER_ENV_FILE}"
else
  : > "${WORKER_ENV_FILE}"
fi

append_env() {
  local key="$1"
  local value="$2"
  /usr/bin/python3 - "$key" "$value" "${WORKER_ENV_FILE}" <<'PY'
import pathlib
import sys

key = sys.argv[1]
value = sys.argv[2]
path = pathlib.Path(sys.argv[3]).expanduser()
path.parent.mkdir(parents=True, exist_ok=True)

lines = []
if path.exists():
    raw = path.read_text(encoding="utf-8").splitlines()
    lines = [line for line in raw if line is not None]

out = []
seen = False
prefix = f"{key}="
for line in lines:
    if line.startswith(prefix):
        if not seen:
            out.append(f"{key}={value}")
            seen = True
        continue
    out.append(line)

if not seen:
    out.append(f"{key}={value}")

path.write_text("\n".join(out) + "\n", encoding="utf-8")
PY
}

append_env "MAC_NODE_PROVIDER" "${NODE_PROVIDER}"
append_env "MAC_NODE_PROVIDER_INSTANCE_ID" "${NODE_ID}"
append_env "MAC_NODE_ID" "${NODE_ID}"
append_env "MAC_NODE_REGION" "${NODE_REGION}"
append_env "MAC_NODE_ZONE" "${NODE_ZONE}"
append_env "MAC_NODE_SECRET" "${NODE_SECRET}"
append_env "ORCHESTRATOR_URL" "${CONTROLLER_URL}"

/usr/bin/python3 - "$AGENT_CONFIG_B64" "$AGENT_CONFIG_PATH" <<'PY'
import base64
import pathlib
import sys

encoded = sys.argv[1]
path = pathlib.Path(sys.argv[2])
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(base64.b64decode(encoded.encode("ascii")).decode("utf-8"), encoding="utf-8")
PY

PYTHON_BIN=""
if command -v /usr/bin/python3 >/dev/null 2>&1; then
  PYTHON_BIN=/usr/bin/python3
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN=python3
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN=python
fi

if [[ -z "${PYTHON_BIN}" ]]; then
  echo "Python is not available, cannot start orchestrator agent." >&2
  exit 1
fi

export PYTHONPATH="${REPO_DIR}/src"
cd "${REPO_DIR}"

if ! "${PYTHON_BIN}" -c "import orchestrator" >/dev/null 2>&1; then
  echo "Python cannot import orchestrator from ${REPO_DIR}/src. Check repository path and PYTHONPATH." >&2
  exit 1
fi

write_launchd() {
  local launch_user="${SUDO_USER:-$USER}"
  local uid
  local home_dir
  uid="$(id -u "${launch_user}" 2>/dev/null || true)"
  home_dir="$(eval echo "~${launch_user}")"
  if [[ -z "${home_dir}" || ! -d "${home_dir}" ]]; then
    return 0
  fi
  if [[ -z "${uid}" || "${uid}" == "0" ]]; then
    return 0
  fi

  local launch_agents_dir="${home_dir}/Library/LaunchAgents"
  local plist_path="${launch_agents_dir}/${PLIST_LABEL}.plist"
  mkdir -p "${launch_agents_dir}"

  cat > "${plist_path}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>-m</string>
    <string>orchestrator.cli</string>
    <string>agent</string>
    <string>--config</string>
    <string>${AGENT_CONFIG_PATH}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_FILE}</string>
  <key>StandardErrorPath</key>
  <string>${LOG_FILE}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONPATH</key>
    <string>${REPO_DIR}/src</string>
  </dict>
</dict>
</plist>
PLIST

  chown "${launch_user}" "${plist_path}" 2>/dev/null || true

  if command -v launchctl >/dev/null 2>&1; then
    launchctl bootstrap "gui/${uid}" "${plist_path}" >/dev/null 2>&1 || \
      launchctl bootout "gui/${uid}" "${plist_path}" >/dev/null 2>&1 || true
    if launchctl bootstrap "gui/${uid}" "${plist_path}" >/dev/null 2>&1; then
      return 0
    fi
  fi

  return 1
}

if command -v launchctl >/dev/null 2>&1 && write_launchd; then
  exit 0
fi

start_agent() {
  if pgrep -f "orchestrator\.cli agent --config \"${AGENT_CONFIG_PATH}\"" >/dev/null 2>&1; then
    return 0
  fi

  nohup env "PYTHONPATH=${REPO_DIR}/src" "${PYTHON_BIN}" -m orchestrator.cli agent --config "${AGENT_CONFIG_PATH}" >> "${LOG_FILE}" 2>&1 &
}

if command -v pgrep >/dev/null 2>&1; then
  if pgrep -f "orchestrator\.cli agent --config \"${AGENT_CONFIG_PATH}\"" >/dev/null 2>&1; then
    exit 0
  fi
fi

start_agent

echo "Scaleway node bootstrap complete for ${NODE_ID}" >&2
