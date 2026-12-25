"""Standalone KR ETF R7 Momentum Swing Bot Server (default port 8503).

Replaces the legacy individual-stock daytrading bot for accounts with
compliance/independence rules (trades ONLY the 10 whitelisted KRX ETFs).

Usage:
    .venv/bin/python -m stockbot.kr_etf_server
"""
from __future__ import annotations

import json
import os
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

from .broker.kis import KISBroker
from .kr_etf_trader import KREtfConfig, KREtfMomentumTrader
from .logger import get_logger

_MAX_BODY_BYTES = 64 * 1024


def _load_dotenv(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


class KREtfRuntime:
    def __init__(self, trader: KREtfMomentumTrader, poll_seconds: int = 60) -> None:
        self.log = get_logger()
        self.trader = trader
        self.poll_seconds = max(15, int(poll_seconds))
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_error: Optional[str] = None
        self.consecutive_errors: int = 0

    @property
    def scheduler_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.scheduler_running:
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="kr-etf-r7-loop", daemon=True)
        self._thread.start()
        self.log.info("KR ETF R7 scheduler started (dry_run=%s, poll=%ds)", self.trader.cfg.dry_run, self.poll_seconds)

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=15)

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                self.trader.tick()
                self.last_error = None
                self.consecutive_errors = 0
            except Exception as exc:
                self.consecutive_errors += 1
                self.last_error = str(exc)
                self.log.warning("KR ETF R7 tick error (#%d): %s", self.consecutive_errors, exc)
                if self.consecutive_errors >= 3:
                    self.trader._notify_error_throttled(
                        "kr_etf_tick_err",
                        f"⚠️ [KR ETF R7] 연속 {self.consecutive_errors}회 틱 오류 발생:\n{str(exc)[:200]}",
                        cooldown_sec=900,
                    )
            self._stop_evt.wait(self.poll_seconds)


def create_server(runtime: KREtfRuntime, host: str = "127.0.0.1", port: int = 8503) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            try:
                if self.path == "/health":
                    health = runtime.trader.get_health()
                    health["scheduler_running"] = runtime.scheduler_running
                    health["poll_seconds"] = runtime.poll_seconds
                    health["last_error"] = runtime.last_error
                    health["consecutive_errors"] = runtime.consecutive_errors
                    self._send_json(200, health)
                    return
                if self.path in ("/", "/api/status"):
                    st = runtime.trader.get_status()
                    st["scheduler_running"] = runtime.scheduler_running
                    st["poll_seconds"] = runtime.poll_seconds
                    st["last_error"] = runtime.last_error
                    st["consecutive_errors"] = runtime.consecutive_errors
                    self._send_json(200, st)
                    return
                self._send_json(404, {"error": "Not found"})
            except Exception as exc:
                runtime.log.warning("KR ETF server GET %s error: %s", self.path, exc)
                self._send_json(500, {"error": str(exc)})

        def do_POST(self) -> None:
            try:
                raw_len = self.headers.get("Content-Length", "0") or "0"
                try:
                    length = int(raw_len)
                except ValueError:
                    self._send_json(400, {"error": "Invalid Content-Length"})
                    return
                if length < 0 or length > _MAX_BODY_BYTES:
                    self._send_json(413, {"error": "Payload too large"})
                    return
                raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
                try:
                    body = json.loads(raw) if raw.strip() else {}
                except Exception:
                    self._send_json(400, {"error": "Invalid JSON body"})
                    return
                if not isinstance(body, dict):
                    self._send_json(400, {"error": "JSON body must be an object"})
                    return

                if self.path == "/api/tick":
                    self._send_json(200, runtime.trader.tick())
                    return

                if self.path == "/api/action":
                    action = str(body.get("action") or "").strip().lower()
                    if action == "pause":
                        runtime.trader.set_paused(True)
                        self._send_json(200, {"ok": True, "paused": True})
                    elif action == "resume":
                        runtime.trader.set_paused(False)
                        self._send_json(200, {"ok": True, "paused": False})
                    elif action == "flatten":
                        self._send_json(200, {"ok": True, **runtime.trader.manual_flatten()})
                    else:
                        self._send_json(400, {"error": f"Unknown action: {action}"})
                    return

                self._send_json(404, {"error": "Not found"})
            except Exception as exc:
                runtime.log.warning("KR ETF server POST %s error: %s", self.path, exc)
                self._send_json(500, {"error": str(exc)})

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def build_trader_from_env() -> KREtfMomentumTrader:
    _load_dotenv(".env")
    cfg = KREtfConfig.from_env()
    is_mock = os.getenv("KR_ETF_KIS_IS_MOCK", "false").strip().lower() in ("1", "true", "yes", "on")
    broker = KISBroker(
        is_mock=is_mock,
        token_cache_path=os.getenv("KIS_TOKEN_CACHE_PATH", ".kis_token_cache.json"),
    )
    return KREtfMomentumTrader(broker=broker, config=cfg)


def main() -> None:
    log = get_logger()
    trader = build_trader_from_env()
    host = os.getenv("KR_ETF_HOST", "127.0.0.1")
    port = int(os.getenv("KR_ETF_PORT", "8503"))
    poll = int(os.getenv("KR_ETF_POLL_SECONDS", "60"))

    runtime = KREtfRuntime(trader=trader, poll_seconds=poll)
    runtime.start()

    # Start quarterly sector-review Telegram notifier & approval watcher (2027Q1+)
    from .quarterly_sector_review import QuarterlyReviewManager, QuarterlyReviewTelegramWatcher

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    raw_allowed = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").strip() or os.getenv("TELEGRAM_CHAT_ID", "").strip()
    allowed_ids = [c.strip() for c in raw_allowed.split(",") if c.strip()]
    q_manager = QuarterlyReviewManager(
        min_quarter=os.getenv("QUARTERLY_REVIEW_MIN_QUARTER", "2027Q1").strip(),
    )
    q_watcher = QuarterlyReviewTelegramWatcher(
        manager=q_manager,
        bot_token=tg_token,
        allowed_chat_ids=allowed_ids,
    )
    q_watcher.start()

    server = create_server(runtime, host=host, port=port)

    def _handle_sigterm(signum: int, frame: Any) -> None:
        log.info("KR ETF R7 server received signal %d, shutting down...", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    log.info("KR ETF R7 server listening on http://%s:%d (dry_run=%s)", host, port, trader.cfg.dry_run)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        q_watcher.stop()
        runtime.stop()
        server.server_close()


if __name__ == "__main__":
    main()
