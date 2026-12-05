#!/usr/bin/env bash
# Hardened git/test/restart workflow for remote code modifications (e.g. via Hermes/Telegram or SSH).
#
# Safety guarantees:
#   1. All remote edits happen on an isolated `remote/<timestamp>-<slug>` branch (never directly on main).
#   2. Secret files (.env, .kis_token_cache.json, *.key, *.pem) are blocked from staging/commit.
#   3. `pytest` MUST pass before merging to the base branch.
#   4. Every apply creates a `pre-remote-*` backup tag for 1-command rollback.
#   5. Restarting stockbot during KRX/NXT trading hours (Mon-Fri 08:00-15:30 KST) is blocked
#      unless `--force-market-hours` is explicitly provided.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="${REMOTE_DEV_REPO_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
BASE_BRANCH="${REMOTE_DEV_BASE_BRANCH:-main}"
LAUNCHD_LABEL="${REMOTE_DEV_LAUNCHD_LABEL:-com.stockbot.dashboard}"
HEALTH_URL="${REMOTE_DEV_HEALTH_URL:-http://127.0.0.1:8501/api/daytrade/status}"

if [[ -n "${REMOTE_DEV_PYTHON:-}" ]]; then
  PYTHON_BIN="$REMOTE_DEV_PYTHON"
elif [[ -x "$REPO_DIR/.venv/bin/python" ]]; then
  PYTHON_BIN="$REPO_DIR/.venv/bin/python"
else
  PYTHON_BIN="$(command -v python3)"
fi

cd "$REPO_DIR"

die() {
  echo "[error] $*" >&2
  exit 1
}

current_branch() {
  git rev-parse --abbrev-ref HEAD
}

is_working_tree_dirty() {
  [[ -n "$(git status --porcelain)" ]]
}

check_forbidden_secrets() {
  local files
  files="$(
    {
      git diff --name-only
      git diff --cached --name-only
      git ls-files --others --exclude-standard
    } | sort -u
  )"
  [[ -z "$files" ]] && return 0

  local f base
  while IFS= read -r f; do
    [[ -z "$f" ]] && continue
    base="$(basename "$f")"
    case "$base" in
      .env|.kis_token_cache.json|*.pem|*.key|id_rsa|id_ed25519)
        die "Forbidden secret file detected in changes: $f"
        ;;
      .env.*)
        if [[ "$base" != ".env.example" ]]; then
          die "Forbidden secret env file detected in changes: $f"
        fi
        ;;
    esac
  done <<< "$files"
}

run_pytest() {
  echo "[test] Running pytest with $PYTHON_BIN ..."
  "$PYTHON_BIN" -m pytest "$@"
}

is_kst_market_hours() {
  # Returns 0 (true) if KST time is Mon-Fri between 08:00 and 15:30 inclusive.
  local dow hm
  if [[ -n "${REMOTE_DEV_NOW_KST:-}" ]]; then
    # Test override format: "YYYY-MM-DD HH:MM"
    "$PYTHON_BIN" - "$REMOTE_DEV_NOW_KST" <<'PY'
import datetime, sys
dt = datetime.datetime.strptime(sys.argv[1], "%Y-%m-%d %H:%M")
in_hours = dt.weekday() < 5 and (8, 0) <= (dt.hour, dt.minute) <= (15, 30)
sys.exit(0 if in_hours else 1)
PY
    return $?
  fi

  dow="$(TZ=Asia/Seoul date +%u)" # 1=Mon .. 7=Sun
  hm="$(TZ=Asia/Seoul date +%H%M)"
  if (( dow >= 1 && dow <= 5 )) && (( 10#$hm >= 800 && 10#$hm <= 1530 )); then
    return 0
  fi
  return 1
}

restart_stockbot() {
  local force_market="${1:-0}"
  if is_kst_market_hours && [[ "$force_market" -ne 1 ]]; then
    echo "[guard] Current KST time is within KRX/NXT trading hours (Mon-Fri 08:00-15:30)." >&2
    echo "[guard] Refusing automatic restart to protect live order monitoring." >&2
    echo "[guard] Re-run with '--force-market-hours' ONLY after explicit user confirmation." >&2
    return 2
  fi

  if [[ -n "${REMOTE_DEV_RESTART_CMD:-}" ]]; then
    echo "[restart] Running custom restart command..."
    bash -c "$REMOTE_DEV_RESTART_CMD"
    return 0
  fi

  local uid_num plist_path
  uid_num="$(id -u)"
  plist_path="$HOME/Library/LaunchAgents/${LAUNCHD_LABEL}.plist"
  if [[ ! -f "$plist_path" ]]; then
    echo "[warn] LaunchAgent plist not found ($plist_path). Skipping launchctl restart."
    return 0
  fi

  echo "[restart] Restarting LaunchAgent $LAUNCHD_LABEL ..."
  if ! launchctl kickstart -k "gui/${uid_num}/${LAUNCHD_LABEL}" 2>/dev/null; then
    launchctl bootout "gui/${uid_num}" "$plist_path" 2>/dev/null || true
    launchctl bootstrap "gui/${uid_num}" "$plist_path"
  fi

  sleep 2
  if command -v curl >/dev/null 2>&1; then
    if curl -sf --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then
      echo "[ok] stockbot health check passed ($HEALTH_URL)"
    else
      die "stockbot restarted but health check failed ($HEALTH_URL)"
    fi
  fi
}

cmd_status() {
  local branch
  branch="$(current_branch)"
  echo "=== Remote Dev Workflow Status ==="
  echo "Repo:         $REPO_DIR"
  echo "Branch:       $branch (base: $BASE_BRANCH)"
  if is_working_tree_dirty; then
    echo "Working tree: DIRTY"
    git status --short | sed 's/^/  /'
  else
    echo "Working tree: clean"
  fi

  local remote_branches
  remote_branches="$(git branch --list 'remote/*' | sed 's/^[* ]*//')"
  if [[ -n "$remote_branches" ]]; then
    echo "Remote branches:"
    printf '%s\n' "$remote_branches" | sed 's/^/  /'
  else
    echo "Remote branches: none"
  fi

  local latest_tag
  latest_tag="$(git tag --list 'pre-remote-*' --sort=-creatordate | head -n 1 || true)"
  echo "Latest rollback tag: ${latest_tag:-none}"

  if command -v curl >/dev/null 2>&1; then
    if curl -sf --max-time 2 "$HEALTH_URL" >/dev/null 2>&1; then
      echo "stockbot API: UP ($HEALTH_URL)"
    else
      echo "stockbot API: DOWN ($HEALTH_URL)"
    fi
  fi
}

cmd_start() {
  local raw_slug="${1:-}"
  [[ -n "$raw_slug" ]] || die "Usage: $0 start <short-slug>"

  local slug
  slug="$(printf '%s' "$raw_slug" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9]+/-/g; s/^-+//; s/-+$//')"
  [[ -n "$slug" ]] || slug="change"

  local branch
  branch="$(current_branch)"
  if [[ "$branch" == remote/* ]]; then
    die "Already on remote branch '$branch'. Run 'verify', 'apply', or 'abort' before starting a new one."
  fi
  if is_working_tree_dirty; then
    die "Working tree has uncommitted changes on '$branch'. Commit or stash them before starting a remote edit."
  fi

  if [[ "$branch" != "$BASE_BRANCH" ]]; then
    git checkout "$BASE_BRANCH"
  fi

  local ts new_branch
  ts="$(date '+%Y%m%d-%H%M%S')"
  new_branch="remote/${ts}-${slug}"
  git checkout -b "$new_branch"
  echo "[ok] Created isolated branch: $new_branch"
}

cmd_verify() {
  local branch
  branch="$(current_branch)"
  echo "=== Verify ($branch) ==="
  check_forbidden_secrets

  echo "--- git status --short ---"
  git status --short || true

  echo "--- git diff --stat (against $BASE_BRANCH) ---"
  git diff --stat "$BASE_BRANCH" || true

  echo "--- unstaged/staged diff summary ---"
  git diff --stat || true

  run_pytest "$@"
  echo "[ok] Verification passed on branch '$branch'."
}

cmd_apply() {
  local commit_msg=""
  local do_restart=0
  local force_market=0

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --message|-m)
        commit_msg="$2"
        shift 2
        ;;
      --restart)
        do_restart=1
        shift
        ;;
      --force-market-hours)
        force_market=1
        shift
        ;;
      *)
        die "Unknown option for apply: $1"
        ;;
    esac
  done

  local branch
  branch="$(current_branch)"
  if [[ "$branch" != remote/* ]]; then
    die "apply must be run from a 'remote/*' branch (current: '$branch')."
  fi

  check_forbidden_secrets
  run_pytest

  if is_working_tree_dirty; then
    git add -A
    check_forbidden_secrets
    if [[ -z "$commit_msg" ]]; then
      commit_msg="remote: ${branch#remote/}"
    fi
    git commit -m "$commit_msg"
  fi

  local ahead_count
  ahead_count="$(git rev-list --count "${BASE_BRANCH}..${branch}")"
  if [[ "$ahead_count" -eq 0 ]]; then
    die "No commits to apply on '$branch' relative to '$BASE_BRANCH'."
  fi

  local backup_tag
  backup_tag="pre-remote-$(date '+%Y%m%d-%H%M%S')"
  git checkout "$BASE_BRANCH"
  git tag -f "$backup_tag" HEAD

  git merge --no-ff "$branch" -m "Merge ${branch} into ${BASE_BRANCH}"
  git branch -d "$branch"

  echo "[ok] Merged '$branch' into '$BASE_BRANCH'."
  echo "[ok] Rollback tag created: $backup_tag"

  if [[ "$do_restart" -eq 1 ]]; then
    restart_stockbot "$force_market"
  fi
}

cmd_restart() {
  local force_market=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --force-market-hours)
        force_market=1
        shift
        ;;
      *)
        die "Unknown option for restart: $1"
        ;;
    esac
  done
  restart_stockbot "$force_market"
}

cmd_rollback() {
  local target=""
  local do_restart=0
  local force_market=0

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --to)
        target="$2"
        shift 2
        ;;
      --restart)
        do_restart=1
        shift
        ;;
      --force-market-hours)
        force_market=1
        shift
        ;;
      *)
        die "Unknown option for rollback: $1"
        ;;
    esac
  done

  if is_working_tree_dirty; then
    die "Working tree is dirty. Clean or abort changes before rollback."
  fi

  if [[ -z "$target" ]]; then
    target="$(git tag --list 'pre-remote-*' --sort=-creatordate | head -n 1 || true)"
    [[ -n "$target" ]] || die "No 'pre-remote-*' rollback tag found."
  fi

  git rev-parse --verify "$target" >/dev/null 2>&1 || die "Rollback target not found: $target"

  local safety_tag
  safety_tag="post-rollback-$(date '+%Y%m%d-%H%M%S')"
  git checkout "$BASE_BRANCH"
  git tag -f "$safety_tag" HEAD
  git reset --hard "$target"

  run_pytest
  echo "[ok] Rolled back '$BASE_BRANCH' to '$target' (previous HEAD saved as '$safety_tag')."

  if [[ "$do_restart" -eq 1 ]]; then
    restart_stockbot "$force_market"
  fi
}

cmd_abort() {
  local clean_untracked=0
  if [[ "${1:-}" == "--clean" ]]; then
    clean_untracked=1
  fi

  local branch
  branch="$(current_branch)"
  if [[ "$branch" != remote/* ]]; then
    die "abort can only be run on a 'remote/*' branch (current: '$branch')."
  fi

  git reset --hard HEAD
  if [[ "$clean_untracked" -eq 1 ]]; then
    git clean -fd
  fi
  git checkout "$BASE_BRANCH"
  git branch -D "$branch"
  echo "[ok] Aborted and deleted branch '$branch'. Returned to '$BASE_BRANCH'."
}

usage() {
  cat <<'EOF'
Usage: ./scripts/remote_dev_workflow.sh <command> [options]

Commands:
  status
      Show branch, working tree, active remote/* branches, rollback tag, and stockbot health.
  start <slug>
      Create an isolated `remote/YYYYMMDD-HHMMSS-<slug>` branch off main.
  verify [pytest args...]
      Check secret-file safety, print diff stat, and run pytest.
  apply [--message "<msg>"] [--restart] [--force-market-hours]
      Re-run pytest, commit if needed, create `pre-remote-*` backup tag, merge to main,
      and optionally restart stockbot (guarded during 08:00-15:30 KST weekday market hours).
  restart [--force-market-hours]
      Restart the stockbot LaunchAgent with KST market-hours guard & health check.
  rollback [--to <tag|ref>] [--restart] [--force-market-hours]
      Reset main to the latest `pre-remote-*` tag (or specified ref) and run pytest.
  abort [--clean]
      Discard the active `remote/*` branch and return cleanly to main.
EOF
}

SUBCMD="${1:-}"
shift || true

case "$SUBCMD" in
  status)   cmd_status "$@" ;;
  start)    cmd_start "$@" ;;
  verify)   cmd_verify "$@" ;;
  apply)    cmd_apply "$@" ;;
  restart)  cmd_restart "$@" ;;
  rollback) cmd_rollback "$@" ;;
  abort)    cmd_abort "$@" ;;
  -h|--help|"") usage ;;
  *) die "Unknown command: $SUBCMD (run '$0 --help')" ;;
esac
