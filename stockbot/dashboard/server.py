"""Lightweight stockbot dashboard server.

Standard-library only (``http.server``). Exposes JSON APIs for:
  * Holdings & account summary (``/api/holdings``, ``/api/account``)
  * 08:00 / 09:00 surging TOP 10 screener (``/api/screener/top10``, ``/api/screener/scan``)
  * Intraday day-trading controls & status (``/api/daytrade/status``, ``/api/daytrade/action``)
  * OHLCV price & SMA chart data (``/api/bars``)
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import threading
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from ..broker import make_broker
from ..config import Config
from ..data import MultiMarketDataProvider, is_korean_symbol
from ..daytrader import DayTrader
from ..logger import get_logger
from ..models import Bar
from ..screener import MarketScreener
from ..technical import analyze_bars
from ..telegram_bot import TelegramCommandBot

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
_log = get_logger()


def compute_sma(closes: List[float], window: int) -> List[Optional[float]]:
    """Simple moving average aligned to ``closes``. None before ``window`` samples."""
    result: List[Optional[float]] = [None] * len(closes)
    if window <= 0 or len(closes) < window:
        return result
    running = sum(closes[:window])
    result[window - 1] = running / window
    for i in range(window, len(closes)):
        running += closes[i] - closes[i - window]
        result[i] = running / window
    return result


def _bar_to_dict(bar: Bar) -> Dict[str, object]:
    return {
        "timestamp": bar.timestamp.isoformat(),
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
    }


def _int_param(
    params: Dict[str, List[str]],
    key: str,
    default: int,
    min_val: int = 1,
    max_val: int = 500,
) -> int:
    raw = params.get(key, [str(default)])[0]
    try:
        return max(min_val, min(max_val, int(raw)))
    except (TypeError, ValueError):
        return default


class _DashboardState:
    """Shared state handed to every request handler."""

    def __init__(
        self,
        config: Config,
        screener: Optional[MarketScreener] = None,
        data_provider: Optional[MultiMarketDataProvider] = None,
    ) -> None:
        self.config = config
        self.data_provider = data_provider or MultiMarketDataProvider()
        self.broker = make_broker(config, data_provider=self.data_provider)
        self.daytrader = DayTrader(
            config=config,
            broker=self.broker,
            data_provider=self.data_provider,
            screener=screener,
        )


class DashboardHandler(SimpleHTTPRequestHandler):
    """Serves static files + ``/api/*`` JSON endpoints."""

    server_version = "StockbotDashboard/2.0"
    protocol_version = "HTTP/1.1"
    state: "_DashboardState"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, directory=STATIC_DIR, **kwargs)

    def log_message(self, fmt: str, *args: object) -> None:  # pragma: no cover
        _log.debug("HTTP %s", fmt % args)

    def _cors_origin(self) -> Optional[str]:
        origin = str(self.headers.get("Origin") or "").strip()
        if origin.startswith(("http://127.0.0.1", "http://localhost", "https://127.0.0.1", "https://localhost")):
            return origin
        return None

    def _send_json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        cors = self._cors_origin()
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, message: str, status: int) -> None:
        self._send_json({"error": message}, status=status)

    def _read_json_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            raise ValueError("Payload too large (max 1MB)")
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        if not raw.strip():
            return {}
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _parse_bool(val: Any, default: bool = False) -> bool:
        if val is None:
            return default
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        s = str(val).strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off", ""):
            return False
        return default

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        cors = self._cors_origin()
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        params = parse_qs(parsed.query)
        try:
            if route == "/api/health":
                self._send_json(
                    {"status": "ok", "time": datetime.now(timezone.utc).isoformat()}
                )
            elif route == "/api/config":
                cfg = self.state.config
                self._send_json(
                    {
                        "broker": cfg.broker,
                        "interval": cfg.interval,
                        "timeframe": cfg.lookback,
                        "symbols": list(cfg.symbols),
                        "initial_cash": cfg.initial_cash,
                        "dry_run": cfg.dry_run,
                        "scan_times": list(cfg.scan_times),
                        "morning_exit_time": (cfg.morning_exit_time or None),
                        "afternoon_prescan_time": (cfg.afternoon_prescan_time or None),
                        "afternoon_buy_time": (cfg.afternoon_buy_time or None),
                        "afternoon_buy_end_time": (cfg.afternoon_buy_end_time or None),
                        "afternoon_max_order_value": cfg.afternoon_max_order_value,
                        "max_order_value": cfg.max_order_value,
                        "max_price": cfg.max_price,
                        "split_buy_enabled": cfg.split_buy_enabled,
                        "split_first_ratio": round(cfg.split_first_ratio * 100, 1),
                        "split_addon_delay_seconds": int(
                            getattr(cfg, "split_addon_delay_seconds", 60) or 0
                        ),
                        "evening_prep_time": (cfg.evening_prep_time or None),
                        "liquidation_time": cfg.liquidation_time,
                        "take_profit_pct": round(cfg.take_profit_pct * 100, 2),
                        "stop_loss_pct": round(cfg.stop_loss_pct * 100, 2),
                        "hard_stop_loss_pct": round(float(getattr(cfg, "hard_stop_loss_pct", 0.05)) * 100, 2),
                        "stop_loss_analysis_enabled": bool(getattr(cfg, "stop_loss_analysis_enabled", True)),
                        "stop_loss_min_signals": int(getattr(cfg, "stop_loss_min_signals", 2)),
                        "stop_loss_require_volume": bool(getattr(cfg, "stop_loss_require_volume", True)),
                        "max_rsi": getattr(cfg, "max_rsi", None),
                        "max_prev_day_return_pct": getattr(cfg, "max_prev_day_return_pct", None),
                        "max_disparity_5d_pct": getattr(cfg, "max_disparity_5d_pct", None),
                        "max_bb_upper_excess_pct": getattr(cfg, "max_bb_upper_excess_pct", None),
                        "entry_filter_enabled": bool(getattr(cfg, "entry_filter_enabled", False)),
                        "entry_gap_exhaustion_min_gap_pct": float(
                            getattr(cfg, "entry_gap_exhaustion_min_gap_pct", 0.0) or 0.0
                        ),
                        "entry_gap_exhaustion_max_intraday_pct": float(
                            getattr(cfg, "entry_gap_exhaustion_max_intraday_pct", 2.0) or 2.0
                        ),
                        "sector_first_enabled": bool(getattr(cfg, "sector_first_enabled", False)),
                        "sector_strict_only": bool(getattr(cfg, "sector_strict_only", False)),
                        "sector_top_k": int(getattr(cfg, "sector_top_k", 5)),
                        "sector_min_change_pct": float(getattr(cfg, "sector_min_change_pct", 1.5)),
                        "sector_min_leader_change_pct": float(
                            getattr(cfg, "sector_min_leader_change_pct", 0.0) or 0.0
                        ),
                        "sector_min_rise_ratio": round(float(getattr(cfg, "sector_min_rise_ratio", 0.55)) * 100, 1),
                        "early_breakout_mode": bool(getattr(cfg, "early_breakout_mode", False)),
                        "early_breakout_min_pct": float(getattr(cfg, "early_breakout_min_pct", 2.5)),
                        "early_breakout_max_pct": float(getattr(cfg, "early_breakout_max_pct", 8.5)),
                        "continuous_trading_enabled": bool(getattr(cfg, "continuous_trading_enabled", False)),
                        "continuous_start_time": getattr(cfg, "continuous_start_time", "09:05"),
                        "continuous_end_time": getattr(cfg, "continuous_end_time", "14:40"),
                        "max_daily_trades": int(getattr(cfg, "max_daily_trades", 3) or 0),
                        "reentry_cooldown_seconds": int(getattr(cfg, "reentry_cooldown_seconds", 300) or 0),
                        "daily_loss_limit_pct": round(float(getattr(cfg, "daily_loss_limit_pct", 0.07) or 0.0) * 100, 1),
                        "dynamic_tp_enabled": bool(getattr(cfg, "dynamic_tp_enabled", False)),
                        "dynamic_tp_activate_pct": round(float(getattr(cfg, "dynamic_tp_activate_pct", 0.03) or 0.03) * 100, 2),
                        "trailing_stop_pct": round(float(getattr(cfg, "trailing_stop_pct", 0.015) or 0.015) * 100, 2),
                        "time_stop_minutes": int(getattr(cfg, "time_stop_minutes", 0) or 0),
                        "ai_advisor_enabled": bool(getattr(cfg, "ai_advisor_enabled", False)),
                        "ai_advisor_backend": getattr(cfg, "ai_advisor_backend", "agy"),
                        "ai_advisor_model": getattr(cfg, "ai_advisor_model", "Gemini Carbon (Low)"),
                        "ai_entry_max_slippage_pct": float(
                            getattr(cfg, "ai_entry_max_slippage_pct", 0.0) or 0.0
                        ),
                        "ai_exit_override_enabled": bool(
                            getattr(cfg, "ai_exit_override_enabled", False)
                        ),
                        "emergency_stop_loss_pct": round(
                            float(getattr(cfg, "emergency_stop_loss_pct", 0.0) or 0.0) * 100, 2
                        ),
                    }
                )
            elif route == "/api/bars":
                self._handle_bars(params)
            elif route == "/api/quote":
                self._handle_quote(params)
            elif route in ("/api/account", "/api/holdings"):
                self._handle_holdings()
            elif route == "/api/screener/top10":
                self._handle_screener_get(params)
            elif route == "/api/daytrade/status":
                self._send_json(self.state.daytrader.status_dict())
            else:
                if route == "/":
                    self.path = "/index.html"
                super().do_GET()
                return
        except Exception as exc:
            self._send_error_json(f"{type(exc).__name__}: {exc}", 500)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        try:
            body = self._read_json_body()
            if route == "/api/screener/scan":
                self._handle_screener_scan(body)
            elif route == "/api/daytrade/action":
                self._handle_daytrade_action(body)
            else:
                self._send_error_json(f"Unknown POST endpoint: {route}", 404)
        except json.JSONDecodeError as exc:
            self._send_error_json(f"Invalid JSON body: {exc}", 400)
        except Exception as exc:
            self._send_error_json(f"{type(exc).__name__}: {exc}", 500)

    # -- handlers --------------------------------------------------------
    def _handle_bars(self, params: Dict[str, List[str]]) -> None:
        symbol = (params.get("symbol", [None])[0] or "").strip()
        if not symbol:
            self._send_error_json("query parameter 'symbol' is required", 400)
            return
        interval = params.get("interval", [self.state.config.interval])[0]
        limit = _int_param(params, "limit", self.state.config.lookback, 10, 500)
        sma_short = _int_param(params, "sma_short", 20, 1, 200)
        sma_long = _int_param(params, "sma_long", 50, 1, 500)

        bars = self.state.data_provider.get_bars(symbol, interval, limit)
        closes = [b.close for b in bars]
        tech = analyze_bars(bars)
        live_quote = self.state.daytrader.get_realtime_quote(symbol)
        self._send_json(
            {
                "symbol": symbol,
                "is_korean": is_korean_symbol(symbol),
                "live_quote": live_quote,
                "bars": [_bar_to_dict(b) for b in bars],
                "sma_short": compute_sma(closes, sma_short),
                "sma_long": compute_sma(closes, sma_long),
                "sma_windows": {"short": sma_short, "long": sma_long},
                "technical": tech.to_dict(),
            }
        )

    def _handle_quote(self, params: Dict[str, List[str]]) -> None:
        raw_single = (params.get("symbol", [None])[0] or "").strip()
        raw_multi = (params.get("symbols", [None])[0] or "").strip()
        if raw_single:
            quote = self.state.daytrader.get_realtime_quote(raw_single)
            self._send_json(quote)
            return
        if raw_multi:
            syms = [s.strip() for s in raw_multi.split(",") if s.strip()][:20]
            quotes = [self.state.daytrader.get_realtime_quote(s) for s in syms]
            self._send_json({"quotes": quotes})
            return
        self._send_error_json("query parameter 'symbol' or 'symbols' is required", 400)

    def _handle_holdings(self) -> None:
        summary = self.state.daytrader.get_holdings()
        self._send_json(summary.to_dict())

    def _handle_screener_get(self, params: Optional[Dict[str, List[str]]] = None) -> None:
        dt = self.state.daytrader
        refresh = ((params or {}).get("refresh", ["false"])[0] or "").strip().lower() in {
            "1", "true", "yes"
        }
        if refresh:
            dt.run_scan(label="manual")
        scans = dt.get_today_scans()
        picks = dt.get_momentum_candidates(max_picks=dt.config.top_n)
        self._send_json(
            {
                "date": dt.today_str(),
                "first_label": dt.first_scan_label,
                "second_label": dt.second_scan_label,
                "first_scan": scans["first"].to_dict() if scans["first"] else None,
                "second_scan": scans["second"].to_dict() if scans["second"] else None,
                "manual_scan": scans["manual"].to_dict() if scans["manual"] else None,
                "latest_scan": scans["latest"].to_dict() if scans["latest"] else None,
                "momentum_picks": [p.to_dict() for p in picks],
                "filters": {
                    "top_n": dt.config.top_n,
                    "min_volume": dt.config.min_volume,
                    "min_return_pct": dt.config.min_return_pct,
                },
            }
        )

    def _handle_screener_scan(self, body: Dict[str, Any]) -> None:
        dt = self.state.daytrader
        label = str(body.get("label") or "manual").strip()
        min_vol = body.get("min_volume")
        min_ret = body.get("min_return_pct")
        snap = dt.run_scan(
            label=label,
            min_volume=int(min_vol) if min_vol is not None else None,
            min_return_pct=float(min_ret) if min_ret is not None else None,
        )
        picks = dt.get_momentum_candidates(max_picks=dt.config.top_n)
        self._send_json(
            {
                "snapshot": snap.to_dict(),
                "momentum_picks": [p.to_dict() for p in picks],
            }
        )

    def _handle_daytrade_action(self, body: Dict[str, Any]) -> None:
        dt = self.state.daytrader
        action = str(body.get("action") or "").strip().lower()

        if action == "start_scheduler":
            started = dt.start_scheduler()
            self._send_json({"ok": True, "started": started, "status": dt.status_dict()})
            return

        if action == "stop_scheduler":
            stopped = dt.stop_scheduler()
            self._send_json({"ok": True, "stopped": stopped, "status": dt.status_dict()})
            return

        if action == "set_dry_run":
            dt.config.dry_run = bool(body.get("dry_run", True))
            self._send_json({"ok": True, "dry_run": dt.config.dry_run, "status": dt.status_dict()})
            return

        if action == "buy_candidates":
            records = dt.execute_morning_buys()
            self._send_json(
                {
                    "ok": True,
                    "records": [r.to_dict() for r in records],
                    "status": dt.status_dict(),
                }
            )
            return

        if action == "afternoon_buy":
            records = dt.execute_afternoon_buys()
            self._send_json(
                {
                    "ok": True,
                    "records": [r.to_dict() for r in records],
                    "status": dt.status_dict(),
                }
            )
            return

        if action == "evening_prep":
            summary = dt.run_evening_prep(notify=self._parse_bool(body.get("notify"), True))
            self._send_json({"ok": True, "summary": summary, "status": dt.status_dict()})
            return

        if action == "buy_symbol":
            symbol = str(body.get("symbol") or "").strip()
            if not symbol:
                self._send_error_json("'symbol' is required", 400)
                return
            price = body.get("price")
            qty = body.get("quantity")
            name = str(body.get("name") or "").strip()
            rec = dt.buy_symbol(
                symbol=symbol,
                price=float(price) if price is not None else None,
                name=name,
                quantity=int(qty) if qty is not None else None,
                reason="DASHBOARD_BUY",
            )
            self._send_json(
                {"ok": True, "record": rec.to_dict(), "status": dt.status_dict()}
            )
            return

        if action == "sell_symbol":
            symbol = str(body.get("symbol") or "").strip()
            if not symbol:
                self._send_error_json("'symbol' is required", 400)
                return
            qty = body.get("quantity")
            allow_lt = self._parse_bool(body.get("allow_long_term"), False)
            rec = dt.sell_symbol(
                symbol=symbol,
                quantity=int(qty) if qty is not None else None,
                reason="DASHBOARD_SELL",
                allow_long_term=allow_lt,
            )
            self._send_json(
                {"ok": True, "record": rec.to_dict(), "status": dt.status_dict()}
            )
            return

        if action == "send_summary":
            notify = self._parse_bool(body.get("notify"), True)
            summary = dt.send_daily_summary(notify=notify)
            self._send_json(
                {
                    "ok": True,
                    "summary": summary,
                    "status": dt.status_dict(),
                }
            )
            return

        if action == "monitor_now":
            include_all = self._parse_bool(body.get("include_all"), False)
            records = dt.monitor_positions(include_all=include_all)
            self._send_json(
                {
                    "ok": True,
                    "records": [r.to_dict() for r in records],
                    "status": dt.status_dict(),
                }
            )
            return

        if action == "liquidate_all":
            include_all = body.get("include_all")
            records = dt.liquidate_day_positions(
                include_all=self._parse_bool(include_all, False) if include_all is not None else None
            )
            self._send_json(
                {
                    "ok": True,
                    "records": [r.to_dict() for r in records],
                    "status": dt.status_dict(),
                }
            )
            return

        if action == "set_no_stoploss":
            symbol = str(body.get("symbol") or "").strip().upper()
            if not symbol:
                self._send_error_json("'symbol' is required", 400)
                return
            enabled = self._parse_bool(body.get("enabled"), True)
            res = dt.set_no_stoploss(symbol, enabled=enabled)
            self._send_json(
                {
                    "ok": True,
                    **res,
                    "status": dt.status_dict(),
                }
            )
            return

        if action == "carryover_next_day":
            symbol = str(body.get("symbol") or "").strip().upper()
            if not symbol:
                self._send_error_json("'symbol' is required", 400)
                return
            active_date = str(body.get("active_date") or "").strip() or None
            res = dt.schedule_next_day_carryover(symbol, active_date=active_date)
            self._send_json(
                {
                    "ok": True,
                    **res,
                    "status": dt.status_dict(),
                }
            )
            return

        self._send_error_json(f"Unsupported action: {action!r}", 400)


def build_server(
    host: str,
    port: int,
    config: Optional[Config] = None,
    screener: Optional[MarketScreener] = None,
    data_provider: Optional[MultiMarketDataProvider] = None,
) -> ThreadingHTTPServer:
    cfg = config or Config()
    state = _DashboardState(cfg, screener=screener, data_provider=data_provider)
    DashboardHandler.state = state  # type: ignore[attr-defined]
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    server.daemon_threads = True
    return server


def main() -> int:
    env_cfg = Config.from_env()
    parser = argparse.ArgumentParser(description="stockbot KRX surge day-trading dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8501)
    parser.add_argument(
        "--broker",
        default=env_cfg.broker or "paper",
        choices=["paper", "kis", "tossinvest", "kiwoom", "ibkr"],
    )
    parser.add_argument(
        "--kis-live",
        action="store_true",
        help="Use KIS live server instead of mock server",
    )
    parser.add_argument(
        "--telegram-bot",
        action="store_true",
        help="Enable standalone Telegram command polling (disable when using Hermes Gateway)",
    )
    parser.add_argument("--symbols", default="005930,000660,035420,AAPL,MSFT")
    parser.add_argument("--cash", type=float, default=env_cfg.initial_cash)
    parser.add_argument(
        "--live",
        action="store_true",
        help="Disable DRY_RUN so orders are actually sent to the broker",
    )
    parser.add_argument(
        "--auto-start",
        action="store_true",
        help="Start the 08:00/09:00/15:15 day-trading scheduler automatically on launch",
    )
    args = parser.parse_args()

    config = env_cfg
    config.broker = args.broker
    config.symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    config.initial_cash = args.cash
    config.interval = "1d"
    config.lookback = 90
    if args.live:
        config.dry_run = False
    if args.kis_live:
        config.kis_is_mock = False

    try:
        server = build_server(args.host, args.port, config)
    except OSError as exc:
        print(f"[error] cannot bind {args.host}:{args.port} - {exc}", flush=True)
        return 1

    if args.auto_start:
        DashboardHandler.state.daytrader.start_scheduler()

    tg_bot: Optional[TelegramCommandBot] = None
    if args.telegram_bot and config.telegram_bot_token:
        tg_bot = TelegramCommandBot(
            daytrader=DashboardHandler.state.daytrader,
            bot_token=config.telegram_bot_token,
            allowed_chat_ids=config.telegram_allowed_chat_ids,
        )
        tg_bot.start()

    url = f"http://{args.host}:{args.port}"
    print(f"[stockbot] dashboard listening on {url}", flush=True)
    print(
        f"[stockbot] broker={config.broker}  dry_run={config.dry_run}  "
        f"scans={config.scan_times}  liquidation={config.liquidation_time}  "
        f"summary={config.summary_time}",
        flush=True,
    )

    shutdown_started = threading.Event()

    def _handle_terminate(signum: int, _frame: object) -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        print(f"\n[stockbot] received signal {signum}, shutting down", flush=True)
        # ThreadingHTTPServer.shutdown() must be invoked from another thread.
        threading.Thread(target=server.shutdown, daemon=True).start()

    prev_sigterm = None
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.signal(signal.SIGTERM, _handle_terminate)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[stockbot] shutting down", flush=True)
    finally:
        if prev_sigterm is not None and hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, prev_sigterm)
        if tg_bot is not None:
            tg_bot.stop()
        DashboardHandler.state.daytrader.stop_scheduler()
        close_broker = getattr(DashboardHandler.state.broker, "close", None)
        if callable(close_broker):
            try:
                close_broker()
            except Exception:
                pass
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
