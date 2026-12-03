"""Tests for macOS / cross-platform compatibility refactoring."""
from __future__ import annotations

import os
import ssl
import stat
import sys
from pathlib import Path
from unittest import mock

import pytest

import ego_agent
from stockbot.broker.kis import KISBroker
from stockbot.broker.kiwoom import KiwoomBroker
from stockbot.config import Config
from stockbot.dashboard.server import build_server
from stockbot.http_utils import default_user_agent, get_ssl_context


def test_ego_agent_resolves_paths_without_windows_hardcoding(monkeypatch, tmp_path):
    monkeypatch.delenv("EGO_BROWSER", raising=False)
    monkeypatch.delenv("EGO_AGENT_DIR", raising=False)
    monkeypatch.setattr(ego_agent.shutil, "which", lambda _name: None)

    browser = ego_agent.resolve_ego_browser()
    assert "C:\\Users\\ezury" not in browser

    script_dir = ego_agent.resolve_script_dir()
    assert script_dir == Path.home() / "ego-agent"

    custom_bin = tmp_path / "my-ego-browser"
    monkeypatch.setenv("EGO_BROWSER", str(custom_bin))
    assert ego_agent.resolve_ego_browser() == str(custom_bin)

    monkeypatch.setenv("EGO_AGENT_DIR", str(tmp_path / "scripts"))
    assert ego_agent.resolve_script_dir() == tmp_path / "scripts"


def test_ego_agent_run_script_handles_relative_script_dir(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ego_agent, "SCRIPT_DIR", Path("rel-scripts"))
    fake_proc = mock.Mock(returncode=0, stdout="ok", stderr="")
    with mock.patch.object(ego_agent.subprocess, "run", return_value=fake_proc) as mrun:
        out = ego_agent.run_script("console.log('ok');", 1)

    assert "ok" in out
    cmd = mrun.call_args.args[0]
    assert cmd[cmd.index("-e") + 1].startswith("await import('file://")
    assert (tmp_path / "rel-scripts" / "round-01.mjs").is_file()


def test_ego_agent_task_done_accepts_result_field(monkeypatch, capsys):
    tc = mock.Mock()
    tc.id = "c1"
    tc.function.name = "task_done"
    tc.function.arguments = '{"result": "macos ok"}'
    msg = mock.Mock(tool_calls=[tc], content="")
    resp = mock.Mock(choices=[mock.Mock(message=msg)])
    fake_client = mock.Mock()
    fake_client.chat.completions.create.return_value = resp

    monkeypatch.setattr(ego_agent, "client", fake_client)
    ego_agent.run_task("check")
    assert "COMPLETE: macos ok" in capsys.readouterr().out


def test_http_utils_ssl_context_and_user_agent(monkeypatch):
    ctx = get_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED

    monkeypatch.setattr("stockbot.http_utils.sys.platform", "darwin")
    ua = default_user_agent("stockbot")
    assert "Macintosh" in ua
    assert ua.endswith("stockbot")


def test_kiwoom_broker_clear_error_on_macos(monkeypatch):
    monkeypatch.setattr("stockbot.broker.kiwoom.sys.platform", "darwin")
    with pytest.raises(RuntimeError) as exc_info:
        KiwoomBroker(account_id="id", account_pw="pw")
    msg = str(exc_info.value)
    assert "BROKER=kis" in msg
    assert "ActiveX/COM" in msg


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission check")
def test_kis_token_cache_uses_0600_permissions(tmp_path):
    cache_file = tmp_path / ".kis_token_cache.json"
    broker = KISBroker(
        app_key="key",
        app_secret="secret",
        account_no="12345678-01",
        is_mock=True,
        token_cache_path=str(cache_file),
        http_request_fn=lambda *a, **kw: {"access_token": "tok123", "expires_in": 3600},
        sleep_fn=lambda _s: None,
    )
    assert broker.ensure_token() == "tok123"
    mode = stat.S_IMODE(cache_file.stat().st_mode)
    assert mode == 0o600


def test_config_fallback_dotenv_loader_and_path_expansion(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "BROKER=kis\nSCAN_STORE_PATH=~/my_scans.json\nKIS_TOKEN_CACHE_PATH=~/my_kis.json\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("BROKER", raising=False)
    monkeypatch.delenv("SCAN_STORE_PATH", raising=False)
    monkeypatch.delenv("KIS_TOKEN_CACHE_PATH", raising=False)
    monkeypatch.setattr("stockbot.config._dotenv_load", None)

    cfg = Config.from_env(str(env_file))
    assert cfg.broker == "kis"
    assert cfg.scan_store_path == str(Path.home() / "my_scans.json")
    assert cfg.kis_token_cache_path == str(Path.home() / "my_kis.json")


def test_dashboard_server_sets_daemon_threads():
    server = build_server("127.0.0.1", 0, config=Config(broker="paper"))
    try:
        assert server.daemon_threads is True
        assert server.allow_reuse_address is True
    finally:
        server.server_close()


def test_main_trading_parse_args_python314_compatible():
    import main_trading

    args = main_trading.parse_args(["--mode", "holdings", "--broker", "paper"])
    assert args.mode == "holdings"
    assert args.broker == "paper"

