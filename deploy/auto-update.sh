#!/usr/bin/env bash
set -euo pipefail

SCRIPT_PARENT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -n "${ADDIPI_REPO_DIR:-}" ]]; then
  REPO_DIR="$ADDIPI_REPO_DIR"
elif [[ -d "$SCRIPT_PARENT/.git" ]]; then
  REPO_DIR="$SCRIPT_PARENT"
else
  REPO_DIR="/home/pi/AddiPi-Agent"
fi
cd "$REPO_DIR"

# Read OCTOPRINT_API_KEY and OCTOPRINT_URL safely from .env without sourcing it
read_env_var() {
  local key="$1"
  local env_file="$REPO_DIR/.env"
  [[ -f "$env_file" ]] || return 0
  python3 -c '
import sys
key, path = sys.argv[1], sys.argv[2]
with open(path, "r", encoding="utf-8", errors="ignore") as f:
    for line in f:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("\"", "'"'"'"):
                v = v[1:-1]
            print(v)
            break
' "$key" "$env_file"
}

OCTOPRINT_API_KEY="${OCTOPRINT_API_KEY:-$(read_env_var OCTOPRINT_API_KEY)}"
OCTOPRINT_URL="${OCTOPRINT_URL:-$(read_env_var OCTOPRINT_URL)}"
OCTOPRINT_URL="${OCTOPRINT_URL:-http://127.0.0.1:5000}"

# Skip update if printer is currently printing or paused
if [[ -n "${OCTOPRINT_API_KEY:-}" ]]; then
  PRINTER_JSON="$(curl -fsS --max-time 5 -H "X-Api-Key: $OCTOPRINT_API_KEY" "${OCTOPRINT_URL%/}/api/printer" 2>/dev/null || true)"
  if [[ -n "$PRINTER_JSON" ]]; then
    IS_BUSY="$(python3 -c '
import json, sys
try:
    flags = json.loads(sys.argv[1]).get("state", {}).get("flags", {})
    print("1" if (flags.get("printing") or flags.get("pausing") or flags.get("paused")) else "0")
except Exception:
    print("0")
' "$PRINTER_JSON")"
    if [[ "$IS_BUSY" == "1" ]]; then
      echo "[auto-update] Printer is busy (printing/paused); skipping update."
      exit 0
    fi
  fi
fi

git fetch origin main --quiet
LOCAL_SHA="$(git rev-parse HEAD)"
REMOTE_SHA="$(git rev-parse origin/main)"

if [[ "$LOCAL_SHA" == "$REMOTE_SHA" ]]; then
  exit 0
fi

echo "[auto-update] Updating $LOCAL_SHA -> $REMOTE_SHA"
CHANGED_FILES="$(git diff --name-only "$LOCAL_SHA" "$REMOTE_SHA")"

git pull --ff-only origin main

if echo "$CHANGED_FILES" | grep -qx 'requirements.txt'; then
  echo "[auto-update] requirements.txt changed; installing dependencies..."
  "$REPO_DIR/venv/bin/pip" install -r "$REPO_DIR/requirements.txt"
fi

echo "[auto-update] Restarting addipi-agent.service..."
sudo -n systemctl restart addipi-agent.service
echo "[auto-update] Update complete."
