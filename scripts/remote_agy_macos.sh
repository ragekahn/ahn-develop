#!/usr/bin/env bash
# Launch or attach to a persistent tmux session for remote Antigravity CLI (agy) access.
# Designed to be run over Tailscale + SSH from a phone (e.g. Termius) or external laptop.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SESSION_NAME="${REMOTE_AGY_SESSION:-agy-dev}"
MODE="agy"

# Ensure common user/Homebrew binary paths are available in non-interactive SSH shells.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --session)
      SESSION_NAME="$2"
      shift 2
      ;;
    --shell)
      MODE="shell"
      shift
      ;;
    --status)
      MODE="status"
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: ./scripts/remote_agy_macos.sh [options]

Options:
  --session <name>  tmux session name (default: agy-dev)
  --shell           Open/attach to an interactive shell window instead of launching agy
  --status          Print Tailscale, SSH, tmux, git, and stockbot health status
  -h, --help        Show this help message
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

print_status() {
  echo "=== Remote Dev Status ($(date '+%Y-%m-%d %H:%M:%S %Z')) ==="
  echo "Repo: $ROOT_DIR"
  echo "Git:  $(git -C "$ROOT_DIR" status -sb | head -n 1)"

  local ts_bin
  ts_bin="$(find_tailscale_bin || true)"
  if [[ -n "$ts_bin" ]]; then
    local ts_ip
    ts_ip="$("$ts_bin" ip -4 2>/dev/null | head -n 1 || true)"
    if [[ -n "$ts_ip" ]]; then
      echo "Tailscale IPv4: $ts_ip"
    else
      echo "Tailscale: installed (not connected yet — run: tailscale up)"
    fi
  else
    echo "Tailscale: not installed"
  fi

  if command -v agy >/dev/null 2>&1; then
    echo "agy CLI: $(command -v agy)"
  else
    echo "agy CLI: not found on PATH"
  fi

  if command -v tmux >/dev/null 2>&1; then
    local sessions
    sessions="$(tmux list-sessions 2>/dev/null || true)"
    if [[ -n "$sessions" ]]; then
      echo "tmux sessions:"
      printf '%s\n' "$sessions" | sed 's/^/  /'
    else
      echo "tmux sessions: none"
    fi
  else
    echo "tmux: not installed (run: brew install tmux)"
  fi

  if command -v curl >/dev/null 2>&1; then
    if curl -sf --max-time 2 "http://127.0.0.1:8501/api/daytrade/status" >/dev/null 2>&1; then
      echo "stockbot API (127.0.0.1:8501): UP"
    else
      echo "stockbot API (127.0.0.1:8501): DOWN"
    fi
  fi
}

if [[ "$MODE" == "status" ]]; then
  print_status
  exit 0
fi

cd "$ROOT_DIR"

if [[ "$MODE" == "agy" ]] && ! command -v agy >/dev/null 2>&1; then
  echo "[error] agy CLI not found on PATH ($PATH)." >&2
  exit 1
fi

if ! command -v tmux >/dev/null 2>&1; then
  echo "[warn] tmux is not installed (recommended: brew install tmux)." >&2
  echo "[warn] Launching directly without persistent session..." >&2
  if [[ "$MODE" == "agy" ]]; then
    exec agy
  else
    exec "${SHELL:-/bin/zsh}" -l
  fi
fi

# Start persistent tmux session if it does not exist yet.
if ! tmux has-session -t "$SESSION_NAME" 2>/dev/null; then
  if [[ "$MODE" == "agy" ]]; then
    tmux new-session -d -s "$SESSION_NAME" -n "agy" -c "$ROOT_DIR" \
      "export PATH=\"$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:\$PATH\"; exec agy"
    tmux new-window -t "$SESSION_NAME" -n "shell" -c "$ROOT_DIR"
    tmux select-window -t "$SESSION_NAME:agy"
  else
    tmux new-session -d -s "$SESSION_NAME" -n "shell" -c "$ROOT_DIR"
  fi
else
  if [[ "$MODE" == "shell" ]]; then
    if tmux list-windows -t "$SESSION_NAME" -F '#W' | grep -qx 'shell'; then
      tmux select-window -t "$SESSION_NAME:shell"
    else
      tmux new-window -t "$SESSION_NAME" -n "shell" -c "$ROOT_DIR"
    fi
  else
    if tmux list-windows -t "$SESSION_NAME" -F '#W' | grep -qx 'agy'; then
      tmux select-window -t "$SESSION_NAME:agy"
    else
      tmux new-window -t "$SESSION_NAME" -n "agy" -c "$ROOT_DIR" \
        "export PATH=\"$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:\$PATH\"; exec agy"
    fi
  fi
fi

if [[ -n "${TMUX:-}" ]]; then
  exec tmux switch-client -t "$SESSION_NAME"
else
  exec tmux attach-session -t "$SESSION_NAME"
fi
