"""Tests for scripts/remote_dev_workflow.sh safety gates and lifecycle."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_SCRIPT = REPO_ROOT / "scripts" / "remote_dev_workflow.sh"


def _run(cmd, cwd: Path, env=None, check: bool = True) -> subprocess.CompletedProcess:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=merged_env,
        text=True,
        capture_output=True,
        check=check,
    )


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    """Create an isolated temporary git repository with a passing pytest suite."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(["git", "init", "-b", "main"], cwd=repo)
    _run(["git", "config", "user.name", "Test User"], cwd=repo)
    _run(["git", "config", "user.email", "test@example.com"], cwd=repo)

    (repo / ".gitignore").write_text(".env\n.kis_token_cache.json\n__pycache__/\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "import app\n\ndef test_value():\n    assert app.VALUE >= 1\n",
        encoding="utf-8",
    )
    _run(["git", "add", "."], cwd=repo)
    _run(["git", "commit", "-m", "initial"], cwd=repo)
    return repo


def _workflow(repo: Path, *args: str, extra_env=None, check: bool = True):
    env = {
        "REMOTE_DEV_REPO_DIR": str(repo),
        "REMOTE_DEV_PYTHON": sys.executable,
        "REMOTE_DEV_BASE_BRANCH": "main",
    }
    if extra_env:
        env.update(extra_env)
    return _run(["bash", str(WORKFLOW_SCRIPT), *args], cwd=repo, env=env, check=check)


def test_start_verify_apply_and_rollback(sample_repo: Path):
    # 1. Start isolated remote branch
    res = _workflow(sample_repo, "start", "Raise Min Volume!")
    assert "Created isolated branch: remote/" in res.stdout
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=sample_repo).stdout.strip()
    assert branch.startswith("remote/")
    assert branch.endswith("-raise-min-volume")

    # 2. Edit file & verify passes
    (sample_repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    verify_res = _workflow(sample_repo, "verify")
    assert "Verification passed" in verify_res.stdout

    # 3. Apply merges into main, deletes remote branch, creates pre-remote-* tag
    apply_res = _workflow(sample_repo, "apply", "--message", "raise value to 2")
    assert "Merged" in apply_res.stdout
    assert "Rollback tag created: pre-remote-" in apply_res.stdout

    head_branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=sample_repo).stdout.strip()
    assert head_branch == "main"
    assert (sample_repo / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"

    # 4. Rollback restores VALUE = 1 cleanly
    rb_res = _workflow(sample_repo, "rollback")
    assert "Rolled back 'main' to 'pre-remote-" in rb_res.stdout
    assert (sample_repo / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_apply_blocks_failing_tests(sample_repo: Path):
    _workflow(sample_repo, "start", "broken-change")
    (sample_repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")

    res = _workflow(sample_repo, "apply", check=False)
    assert res.returncode != 0
    # Must remain on remote/* branch and NOT merge to main
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=sample_repo).stdout.strip()
    assert branch.startswith("remote/")


def test_verify_and_apply_block_secret_files(sample_repo: Path):
    _workflow(sample_repo, "start", "secret-leak")
    (sample_repo / "private.key").write_text("SECRET_KEY_MATERIAL\n", encoding="utf-8")

    res = _workflow(sample_repo, "verify", check=False)
    assert res.returncode != 0
    assert "Forbidden secret file" in res.stderr


def test_abort_discards_branch_and_returns_to_main(sample_repo: Path):
    _workflow(sample_repo, "start", "temp-experiment")
    (sample_repo / "app.py").write_text("VALUE = 99\n", encoding="utf-8")

    res = _workflow(sample_repo, "abort")
    assert "Aborted and deleted branch" in res.stdout
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=sample_repo).stdout.strip()
    assert branch == "main"
    assert (sample_repo / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_restart_guarded_during_kst_market_hours(sample_repo: Path, tmp_path: Path):
    marker = tmp_path / "restarted.txt"
    restart_cmd = f"echo restarted > {marker}"

    # Wednesday 10:15 KST -> inside market hours (08:00-15:30), must refuse without force
    res_blocked = _workflow(
        sample_repo,
        "restart",
        extra_env={
            "REMOTE_DEV_NOW_KST": "2026-12-09 10:15",
            "REMOTE_DEV_RESTART_CMD": restart_cmd,
        },
        check=False,
    )
    assert res_blocked.returncode == 2
    assert "KRX/NXT trading hours" in res_blocked.stderr
    assert not marker.exists()

    # With explicit --force-market-hours -> allowed
    res_forced = _workflow(
        sample_repo,
        "restart",
        "--force-market-hours",
        extra_env={
            "REMOTE_DEV_NOW_KST": "2026-12-09 10:15",
            "REMOTE_DEV_RESTART_CMD": restart_cmd,
        },
    )
    assert res_forced.returncode == 0
    assert marker.exists()

    # After market hours (Wednesday 16:00 KST) -> allowed without force
    marker.unlink()
    res_after = _workflow(
        sample_repo,
        "restart",
        extra_env={
            "REMOTE_DEV_NOW_KST": "2026-12-09 16:00",
            "REMOTE_DEV_RESTART_CMD": restart_cmd,
        },
    )
    assert res_after.returncode == 0
    assert marker.exists()
