"""Standalone US SOXL/SOXS Volatility Switching Bot Server (default port 8502).

Completely isolated from the domestic Korean daytrading dashboard (port 8501):
  * Loads ``.env.us`` (or ``US_ENV_FILE``) instead of ``.env``.
  * Defaults to dry-run (``US_DRY_RUN=true``) using ``USPaperBroker`` + live
    Yahoo extended-hours quotes.
  * When ``US_DRY_RUN=false``, connects to a separate KIS account via
    ``US_KIS_APP_KEY`` / ``US_KIS_APP_SECRET`` / ``US_KIS_ACCOUNT_NO``.

Usage:
    .venv/bin/python -m stockbot.us_soxl_server
"""
from __future__ import annotations

import json
import math
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

from .broker.kis_us import KISUSBroker, USPaperBroker
from .logger import get_logger
from .us_soxl_trader import USSoxlConfig, USSoxlSoxsTrader

_MAX_BODY_BYTES = 64 * 1024


def load_us_env(path: Optional[str] = None) -> None:
    """Load key=value pairs from .env.us without overwriting explicit env vars."""
    env_path = path or os.getenv("US_ENV_FILE", ".env.us")
    if not env_path or not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if v and v[0] in ('"', "'"):
                quote_ch = v[0]
                end_idx = v.find(quote_ch, 1)
                v = v[1:end_idx] if end_idx != -1 else v[1:]
            else:
                if " #" in v:
                    v = v.split(" #", 1)[0].strip()
            if k and k not in os.environ:
                os.environ[k] = v


class USSoxlRuntime:
    def __init__(self, trader: USSoxlSoxsTrader, poll_seconds: int = 60, bot_label: str = "") -> None:
        self.log = get_logger()
        self.trader = trader
        self.poll_seconds = max(10, int(poll_seconds))
        if not bot_label:
            mode = trader.cfg.strategy_mode
            if mode == "us_1x_r8":
                pair = "R8"
            elif mode == "h1_r8_hybrid":
                pair = f"{trader.cfg.bull_symbol}+R8"
            else:
                pair = f"{trader.cfg.bull_symbol}/{trader.cfg.bear_symbol}"
            tag = "DRY" if trader.cfg.dry_run else "LIVE"
            bot_label = f"{pair}:{tag}"
        self.bot_label = bot_label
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
        self._thread = threading.Thread(target=self._loop, name="us-soxl-loop", daemon=True)
        self._thread.start()
        self.log.info(
            "US SOXL/SOXS scheduler started (dry_run=%s, poll=%ds)",
            self.trader.cfg.dry_run,
            self.poll_seconds,
        )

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
                self.log.warning("US SOXL/SOXS tick error (#%d): %s", self.consecutive_errors, exc)
                if self.consecutive_errors >= 3:
                    self.trader._notify_error_throttled(
                        f"us_tick_err:{self.bot_label}",
                        f"⚠️ [US BOT {self.bot_label}] 연속 {self.consecutive_errors}회 틱 오류 발생:\n{str(exc)[:200]}",
                        cooldown_sec=900,
                    )
            self._stop_evt.wait(self.poll_seconds)


def create_server(runtime: USSoxlRuntime, host: str = "127.0.0.1", port: int = 8502) -> ThreadingHTTPServer:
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
                    status = runtime.trader.get_status()
                    status["scheduler_running"] = runtime.scheduler_running
                    status["poll_seconds"] = runtime.poll_seconds
                    status["last_error"] = runtime.last_error
                    status["consecutive_errors"] = runtime.consecutive_errors
                    self._send_json(200, status)
                    return
                self._send_json(404, {"error": "Not found"})
            except Exception as exc:
                runtime.log.warning("US server GET %s error: %s", self.path, exc)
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
                body_raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
                try:
                    body = json.loads(body_raw) if body_raw.strip() else {}
                except Exception:
                    self._send_json(400, {"error": "Invalid JSON body"})
                    return
                if not isinstance(body, dict):
                    self._send_json(400, {"error": "JSON body must be an object"})
                    return

                if self.path == "/api/tick":
                    res = runtime.trader.tick()
                    self._send_json(200, res)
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
                        res = runtime.trader.manual_flatten()
                        self._send_json(200, {"ok": True, **res})
                    elif action == "reset_paper":
                        cash = body.get("cash_usd")
                        cash_val: Optional[float] = None
                        if cash is not None:
                            cash_val = float(cash)
                            if not math.isfinite(cash_val) or cash_val <= 0:
                                self._send_json(400, {"error": "cash_usd must be a positive finite number"})
                                return
                        try:
                            runtime.trader.reset_paper(cash_val)
                            self._send_json(200, {"ok": True, "reset": True})
                        except ValueError as exc:
                            self._send_json(400, {"error": str(exc)})
                    else:
                        self._send_json(400, {"error": f"Unknown action: {action}"})
                    return

                self._send_json(404, {"error": "Not found"})
            except Exception as exc:
                runtime.log.warning("US server POST %s error: %s", self.path, exc)
                self._send_json(500, {"error": str(exc)})

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def _build_quote_fn(broker_kind: str, shared_toss_broker: Optional[Any] = None) -> Optional[Any]:
    """Build 3-tier US live quote function: KIS (bid/ask) -> Toss API -> Yahoo."""
    log = get_logger()
    quote_source = os.getenv("US_QUOTE_SOURCE", broker_kind).strip().lower()

    kis_q = None
    if quote_source == "kis":
        if not os.getenv("US_KIS_APP_KEY", "").strip():
            # Load only KIS quote credentials from .env.us without overwriting bot settings
            if os.path.exists(".env.us"):
                with open(".env.us", "r", encoding="utf-8") as f:
                    for raw in f:
                        line = raw.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k = k.strip()
                        if k in ("US_KIS_APP_KEY", "US_KIS_APP_SECRET", "US_KIS_ACCOUNT_NO", "US_KIS_ACCOUNT_PRDT_CD", "US_KIS_IS_MOCK", "US_KIS_TOKEN_CACHE_PATH"):
                            v = v.strip().strip('"').strip("'").split(" #", 1)[0].strip()
                            os.environ.setdefault(k, v)
        if os.getenv("US_KIS_APP_KEY", "").strip() and os.getenv("US_KIS_APP_SECRET", "").strip():
            is_mock_q = os.getenv("US_KIS_IS_MOCK", "false").strip().lower() in ("1", "true", "yes", "on")
            kis_q = KISUSBroker(
                is_mock=is_mock_q,
                token_cache_path=os.getenv("US_KIS_TOKEN_CACHE_PATH", ".kis_us_token_cache.json"),
            )

    toss_q = shared_toss_broker
    if toss_q is None and (broker_kind in ("toss", "tossinvest") or quote_source in ("toss", "tossinvest")):
        if not os.getenv("TOSSEST_CLIENT_ID"):
            load_us_env(".env")
        if os.getenv("TOSSEST_CLIENT_ID", "").strip() and os.getenv("TOSSEST_CLIENT_SECRET", "").strip():
            from .broker.tossinvest import TossInvestBroker

            toss_q = TossInvestBroker(market="US")

    if kis_q is None and toss_q is None:
        return None

    from .broker.kis_us import fetch_yahoo_us_quote

    def _quote(sym: str) -> Any:
        if kis_q is not None:
            try:
                q = kis_q.get_quote(sym)
                if q and q.price > 0:
                    return q
            except Exception as exc:
                log.warning("KIS quote failed for %s -> fallback: %s", sym, exc)
        if toss_q is not None:
            try:
                return toss_q.get_toss_quote(sym)
            except Exception as exc:
                log.warning("Toss quote failed for %s -> Yahoo fallback: %s", sym, exc)
        return fetch_yahoo_us_quote(sym)

    return _quote


def _inherit_keys_from_file(path: str, allowed_keys: tuple[str, ...]) -> None:
    if not path or not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k not in allowed_keys:
                continue
            v = v.strip().strip('"').strip("'").split(" #", 1)[0].strip()
            if v and not os.getenv(k, "").strip():
                os.environ[k] = v


def build_trader_from_env() -> USSoxlSoxsTrader:
    load_us_env()
    _inherit_keys_from_file(".env.us", ("US_TELEGRAM_BOT_TOKEN", "US_TELEGRAM_CHAT_ID"))
    cfg = USSoxlConfig.from_env()
    broker_kind = os.getenv("US_BROKER", "kis").strip().lower()
    if cfg.dry_run:
        quote_fn = _build_quote_fn(broker_kind)
        broker: Any = USPaperBroker(
            initial_cash_usd=float(os.getenv("US_INITIAL_CASH_USD", "10000")),
            fee_rate=float(os.getenv("US_PAPER_FEE_RATE", "0.0007")),
            state_path=os.getenv("US_PAPER_STATE_PATH", "data/us_soxl_paper_state.json"),
            quote_fn=quote_fn,
        )
    elif broker_kind in ("toss", "tossinvest"):
        if not os.getenv("TOSSEST_CLIENT_ID"):
            load_us_env(".env")
        from .broker.tossinvest import TossInvestBroker

        broker = TossInvestBroker(market="US")
        broker._quote_fn = _build_quote_fn(broker_kind, shared_toss_broker=broker)
    else:
        is_mock = os.getenv("US_KIS_IS_MOCK", "true").strip().lower() in ("1", "true", "yes", "on")
        broker = KISUSBroker(
            is_mock=is_mock,
            token_cache_path=os.getenv("US_KIS_TOKEN_CACHE_PATH", ".kis_us_token_cache.json"),
        )
    return USSoxlSoxsTrader(broker=broker, config=cfg)


def main() -> None:
    log = get_logger()
    trader = build_trader_from_env()
    host = os.getenv("US_HOST", "127.0.0.1")
    port = int(os.getenv("US_PORT", "8502"))
    poll = int(os.getenv("US_POLL_SECONDS", "60"))
    mode = trader.cfg.strategy_mode
    if mode == "us_1x_r8":
        pair = "R8"
    elif mode == "h1_r8_hybrid":
        pair = f"{trader.cfg.bull_symbol}+R8"
    else:
        pair = f"{trader.cfg.bull_symbol}/{trader.cfg.bear_symbol}"
    tag = "DRY" if trader.cfg.dry_run else "LIVE"
    runtime = USSoxlRuntime(trader=trader, poll_seconds=poll, bot_label=f"{pair}:{port}:{tag}")
    runtime.start()
    server = create_server(runtime, host=host, port=port)

    def _handle_sigterm(signum: int, frame: Any) -> None:
        log.info("US SOXL/SOXS server received signal %d, shutting down...", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    log.info("US SOXL/SOXS server listening on http://%s:%d (dry_run=%s)", host, port, trader.cfg.dry_run)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        runtime.stop()
        server.server_close()


if __name__ == "__main__":
    main()
