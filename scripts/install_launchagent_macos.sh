#!/usr/bin/env bash
# Install or uninstall a macOS LaunchAgent for stockbot.dashboard (with caffeinate -i).
set -euo pipefail

LABEL="com.stockbot.dashboard"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/$LABEL.plist"
LOG_DIR="$HOME/Library/Logs/stockbot"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="$ROOT_DIR/.venv/bin/python"

UNINSTALL=0
BROKER="kis"
HOST="127.0.0.1"
PORT="8501"
LIVE=0
KIS_LIVE=0
AUTO_START=1
TELEGRAM_BOT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall)    UNINSTALL=1; shift ;;
    --broker)       BROKER="$2"; shift 2 ;;
    --host)         HOST="$2"; shift 2 ;;
    --port)         PORT="$2"; shift 2 ;;
    --live)         LIVE=1; shift ;;
    --kis-live)     KIS_LIVE=1; shift ;;
    --no-auto-start) AUTO_START=0; shift ;;
    --telegram-bot) TELEGRAM_BOT=1; shift ;;
    -h|--help)
      cat <<'EOF'
Usage: ./scripts/install_launchagent_macos.sh [options]

Options:
  --broker <name>     Broker backend (default: kis)
  --host <addr>       Bind address (default: 127.0.0.1)
  --port <port>       Port number (default: 8501)
  --live              Disable DRY_RUN (real broker orders)
  --kis-live          Use KIS live server instead of mock
  --no-auto-start     Do not auto-start the 08:00/09:00/15:15 scheduler
  --telegram-bot      Enable standalone Telegram polling bot (omit when using Hermes)
  --uninstall         Stop and remove the LaunchAgent
EOF
      exit 0
      ;;
    *)
      echo "[error] Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

UID_NUM="$(id -u)"

if [[ "$UNINSTALL" -eq 1 ]]; then
  launchctl bootout "gui/$UID_NUM" "$PLIST_PATH" 2>/dev/null || true
  rm -f "$PLIST_PATH"
  echo "[launchd] Removed $PLIST_PATH"
  exit 0
fi

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "[error] $PYTHON_BIN not found. Run ./scripts/setup_macos.sh first." >&2
  exit 1
fi

mkdir -p "$PLIST_DIR" "$LOG_DIR"

EXTRA_ARGS=""
if [[ "$AUTO_START" -eq 1 ]]; then
  EXTRA_ARGS+="    <string>--auto-start</string>"$'\n'
fi
if [[ "$LIVE" -eq 1 ]]; then
  EXTRA_ARGS+="    <string>--live</string>"$'\n'
fi
if [[ "$KIS_LIVE" -eq 1 ]]; then
  EXTRA_ARGS+="    <string>--kis-live</string>"$'\n'
fi
if [[ "$TELEGRAM_BOT" -eq 1 ]]; then
  EXTRA_ARGS+="    <string>--telegram-bot</string>"$'\n'
fi

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>WorkingDirectory</key>
  <string>${ROOT_DIR}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/caffeinate</string>
    <string>-i</string>
    <string>${PYTHON_BIN}</string>
    <string>-m</string>
    <string>stockbot.dashboard</string>
    <string>--host</string>
    <string>${HOST}</string>
    <string>--port</string>
    <string>${PORT}</string>
    <string>--broker</string>
    <string>${BROKER}</string>
${EXTRA_ARGS}  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/dashboard.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/dashboard.stderr.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
</dict>
</plist>
EOF

launchctl bootout "gui/$UID_NUM" "$PLIST_PATH" 2>/dev/null || true
launchctl bootstrap "gui/$UID_NUM" "$PLIST_PATH"

echo "[launchd] Installed and started $LABEL"
echo "[launchd] Dashboard: http://${HOST}:${PORT}"
echo "[launchd] Logs:      ${LOG_DIR}/dashboard.stdout.log"
echo "[launchd] Uninstall: ./scripts/install_launchagent_macos.sh --uninstall"
