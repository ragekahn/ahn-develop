#!/usr/bin/env bash
# Set up macOS remote access for ahn-develop:
#   A) Tailscale + SSH + tmux + agy (remote coding & dashboard via tailscale serve)
#   B) Hermes Agent skills sync (stockbot + ahn-dev safe remote code modification)
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

INSTALL_DEPS=0
SYNC_HERMES=1
ENABLE_TAILSCALE_SERVE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --install-deps)
      INSTALL_DEPS=1
      shift
      ;;
    --no-hermes-sync)
      SYNC_HERMES=0
      shift
      ;;
    --tailscale-serve)
      ENABLE_TAILSCALE_SERVE=1
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: ./scripts/setup_remote_macos.sh [options]

Options:
  --install-deps      Install missing tmux / tailscale via Homebrew
  --no-hermes-sync    Skip copying hermes skills to ~/.hermes/skills/
  --tailscale-serve   Expose http://127.0.0.1:8501 inside your private Tailnet via `tailscale serve`
  -h, --help          Show this help message
EOF
      exit 0
      ;;
    *)
      echo "[error] Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

find_tailscale_bin() {
  if command -v tailscale >/dev/null 2>&1; then
    command -v tailscale
  elif [[ -x "/Applications/Tailscale.app/Contents/MacOS/Tailscale" ]]; then
    echo "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
  fi
}

echo "=== [1/4] Checking Homebrew dependencies (tmux, tailscale) ==="
if ! command -v tmux >/dev/null 2>&1; then
  if [[ "$INSTALL_DEPS" -eq 1 ]] && command -v brew >/dev/null 2>&1; then
    echo "[install] brew install tmux"
    brew install tmux
  else
    echo "[missing] tmux -> install with: brew install tmux (or re-run with --install-deps)"
  fi
else
  echo "[ok] tmux: $(command -v tmux)"
fi

TS_BIN="$(find_tailscale_bin || true)"
if [[ -z "$TS_BIN" ]]; then
  if [[ "$INSTALL_DEPS" -eq 1 ]] && command -v brew >/dev/null 2>&1; then
    echo "[install] brew install --cask tailscale"
    brew install --cask tailscale
    TS_BIN="$(find_tailscale_bin || true)"
  else
    echo "[missing] Tailscale -> install Tailscale Mac app: brew install --cask tailscale (or App Store)"
  fi
else
  echo "[ok] tailscale: $TS_BIN"
fi

echo ""
echo "=== [2/4] Syncing Hermes Agent skills (~/.hermes/skills) ==="
if [[ "$SYNC_HERMES" -eq 1 ]]; then
  mkdir -p "$HOME/.hermes/skills/stockbot" "$HOME/.hermes/skills/ahn-dev"
  cp "$ROOT_DIR/hermes/stockbot/SKILL.md" "$HOME/.hermes/skills/stockbot/SKILL.md"
  cp "$ROOT_DIR/hermes/ahn-dev/SKILL.md" "$HOME/.hermes/skills/ahn-dev/SKILL.md"
  echo "[ok] Synced ~/.hermes/skills/stockbot/SKILL.md"
  echo "[ok] Synced ~/.hermes/skills/ahn-dev/SKILL.md"
else
  echo "[skip] Hermes skill sync skipped (--no-hermes-sync)"
fi

echo ""
echo "=== [3/4] Checking Tailscale connection & dashboard serve ==="
TS_IP=""
if [[ -n "$TS_BIN" ]]; then
  TS_IP="$("$TS_BIN" ip -4 2>/dev/null | head -n 1 || true)"
  if [[ -n "$TS_IP" ]]; then
    echo "[ok] Tailscale IPv4: $TS_IP"
    if [[ "$ENABLE_TAILSCALE_SERVE" -eq 1 ]]; then
      echo "[serve] Configuring Tailnet-only HTTPS proxy for http://127.0.0.1:8501 ..."
      "$TS_BIN" serve --bg http://127.0.0.1:8501
      "$TS_BIN" serve status || true
    else
      echo "[tip] To view stockbot dashboard from your phone over Tailnet HTTPS:"
      echo "      $TS_BIN serve --bg http://127.0.0.1:8501"
    fi
  else
    echo "[action] Open Tailscale.app and sign in (or run: $TS_BIN up)"
  fi
fi

echo ""
echo "=== [4/4] Next steps on macOS ==="
CURRENT_USER="$(whoami)"
TARGET_HOST="${TS_IP:-<TAILSCALE_IP>}"
cat <<EOF
1. Enable SSH (Remote Login) on macOS:
   System Settings -> General -> Sharing -> Remote Login (ON)
   (Allow access only for your user: ${CURRENT_USER})

2. Add your phone/laptop SSH public key to ~/.ssh/authorized_keys
   (Recommended: disable password login in /etc/ssh/sshd_config.d/99-key-only.conf)

3. Connect from external laptop or mobile SSH app (Termius / Blink):
   ssh ${CURRENT_USER}@${TARGET_HOST} -t "${ROOT_DIR}/scripts/remote_agy_macos.sh"

4. Check remote status anytime:
   ${ROOT_DIR}/scripts/remote_agy_macos.sh --status

5. Ensure Hermes Gateway is running for Telegram commands:
   hermes gateway status || hermes gateway install
EOF
