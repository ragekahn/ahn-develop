"""Command-line entry point for stockbot.

Examples
--------
# 1. 내 보유종목 조회 (토스증권 또는 모의투자):
python main_trading.py --mode holdings --broker tossinvest
python main_trading.py --mode holdings --broker paper

# 2. 거래량·수익률 상위 급등주 TOP 10 즉시 조회:
python main_trading.py --mode scan
python main_trading.py --mode scan --scan-label 08:00 --min-volume 100000 --min-return 2.0

# 3. 08:00·09:00 급등주 당일매매 자동 스케줄러 (기본 DRY_RUN 안전모드):
python main_trading.py --mode daytrade --broker tossinvest
# 실주문 실행 시 --live 추가:
python main_trading.py --mode daytrade --broker tossinvest --live

# 4. 기존 SMA 크로스오버 전략 실행:
python main_trading.py --mode sma --symbols 005930,AAPL --broker paper --dry-run
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from typing import Optional

from stockbot.broker import make_broker
from stockbot.config import Config
from stockbot.data import MultiMarketDataProvider
from stockbot.daytrader import DayTrader
from stockbot.engine import TradingEngine
from stockbot.logger import get_logger
from stockbot.portfolio import format_portfolio_table
from stockbot.screener import format_screener_table
from stockbot.strategy import SMACrossoverStrategy
from stockbot.telegram_bot import TelegramCommandBot


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="stockbot — KRX 급등주 당일매매 & 멀티마켓 봇")
    p.add_argument(
        "--mode",
        default="daytrade",
        choices=["holdings", "scan", "daytrade", "sma"],
        help="실행 모드: holdings(보유종목), scan(TOP10 급등주), daytrade(당일매매), sma(기존 이평선)",
    )
    p.add_argument(
        "--symbols",
        default="",
        help="Comma-separated watchlist (required for --mode sma), e.g. '005930,000660,AAPL'",
    )
    p.add_argument(
        "--broker",
        default=None,
        choices=["paper", "kis", "tossinvest", "ibkr", "kiwoom"],
        help="브로커 백엔드 (미지정 시 .env BROKER 또는 paper)",
    )
    p.add_argument("--kis-live", action="store_true", help="한국투자증권 실전 서버 사용 (기본은 모의투자)")
    p.add_argument(
        "--telegram-bot",
        action="store_true",
        help="텔레그램 수동 명령어 봇(getUpdates 폴링) 함께 실행 (헤르메스 미사용 시)",
    )
    # Day-trading / Screener options
    p.add_argument("--scan-label", default="manual", help="스캔 라벨 (08:00 / 09:00 / manual)")
    p.add_argument("--top-n", type=int, default=None, help="조회할 상위 종목 수 (기본 10)")
    p.add_argument("--min-volume", type=int, default=None, help="최소 거래량 필터 (기본 100,000)")
    p.add_argument("--min-return", type=float, default=None, help="최소 수익률 %% 필터 (기본 2.0)")
    p.add_argument("--require-tech", action="store_true", help="정배열/골든크로스/신고가 충족 종목만 엄격 선별")
    p.add_argument("--no-tech", action="store_true", help="차트 기술적 분석 비활성화 (수급·수익률만 사용)")
    p.add_argument("--max-buy", type=int, default=None, help="아침 자동매수 최대 종목 수 (기본 3)")
    p.add_argument("--take-profit", type=float, default=None, help="목표 익절률 %% (기본 5.0)")
    p.add_argument("--stop-loss", type=float, default=None, help="1단계 소프트 손절 기준 %% (기본 3.0)")
    p.add_argument("--hard-stop-loss", type=float, default=None, help="2단계 하드 손절 기준 %% (기본 5.0)")
    p.add_argument(
        "--no-stop-loss-analysis",
        action="store_true",
        help="소프트 손절 구간 분봉 추세 분석 비활성화 (1단계 도달 시 즉시 손절)",
    )
    p.add_argument("--liquidation-time", default=None, help="당일 전량 청산 시각 KST (기본 15:15)")
    p.add_argument("--afternoon-buy-time", default=None, help="오후 추가 매수 시각 KST (예: 14:00)")
    p.add_argument("--afternoon-max-order-value", type=float, default=None, help="오후 추가 매수 금액 한도(원)")
    p.add_argument("--monitor-interval", type=int, default=None, help="장중 모니터링 주기(초, 기본 30)")
    p.add_argument(
        "--run-once",
        action="store_true",
        help="daytrade 모드에서 스케줄러 1회 tick만 실행 후 종료",
    )
    # SMA options
    p.add_argument("--strategy", default="sma", choices=["sma"])
    p.add_argument("--fast", type=int, default=10, help="Fast SMA period")
    p.add_argument("--slow", type=int, default=30, help="Slow SMA period")
    p.add_argument("--size", type=int, default=1, help="Shares per order (sma mode)")
    p.add_argument("--interval", default="1d", help="Bar interval (default 1d)")
    p.add_argument("--bars", type=int, default=60, help="Number of bars to fetch")
    p.add_argument("--max-order-value", type=float, default=None, help="Max notional per order")
    p.add_argument("--cash", type=float, default=None, help="Override initial cash for paper broker")
    p.add_argument("--cycles", type=int, default=1, help="Number of cycles to run (sma mode)")
    p.add_argument("--cycle-interval", type=int, default=30, help="Seconds between cycles (sma mode)")
    p.add_argument("--verbose", action="store_true", help="Debug logging")
    p.add_argument("--dry-run", action="store_true", help="신호만 기록하고 실주문 전송 안 함")
    p.add_argument("--live", action="store_true", help="DRY_RUN 해제 (실제 브로커 주문 전송)")
    return p.parse_args(argv)


def build_config(args: argparse.Namespace) -> Config:
    cfg = Config.from_env()
    if args.broker:
        cfg.broker = args.broker
    if args.kis_live:
        cfg.kis_is_mock = False
    if args.symbols:
        cfg.symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if args.interval:
        cfg.interval = args.interval
    if args.bars:
        cfg.bars_limit = args.bars
    if args.max_order_value is not None:
        cfg.max_order_value = args.max_order_value if args.max_order_value > 0 else None
    if args.cash is not None:
        cfg.initial_cash = args.cash
    if args.top_n is not None:
        cfg.top_n = args.top_n
    if args.min_volume is not None:
        cfg.min_volume = args.min_volume
    if args.min_return is not None:
        cfg.min_return_pct = args.min_return
    if args.require_tech:
        cfg.require_technical_signal = True
    if args.no_tech:
        cfg.enable_technical_analysis = False
    if args.max_buy is not None:
        cfg.max_buy_count = args.max_buy
    if args.take_profit is not None:
        cfg.take_profit_pct = args.take_profit / 100.0
    if args.stop_loss is not None:
        cfg.stop_loss_pct = args.stop_loss / 100.0
    if args.hard_stop_loss is not None:
        cfg.hard_stop_loss_pct = args.hard_stop_loss / 100.0
    if args.no_stop_loss_analysis:
        cfg.stop_loss_analysis_enabled = False
    if args.liquidation_time:
        cfg.liquidation_time = args.liquidation_time
    if args.afternoon_buy_time is not None:
        cfg.afternoon_buy_time = args.afternoon_buy_time.strip()
    if args.afternoon_max_order_value is not None:
        cfg.afternoon_max_order_value = (
            args.afternoon_max_order_value if args.afternoon_max_order_value > 0 else None
        )
    if args.monitor_interval is not None:
        cfg.monitor_interval_seconds = args.monitor_interval

    if args.live:
        cfg.dry_run = False
    elif args.dry_run:
        cfg.dry_run = True
    return cfg


def build_engine(args: argparse.Namespace) -> TradingEngine:
    config = build_config(args)
    data = MultiMarketDataProvider()
    broker = make_broker(config, data)
    strategy = SMACrossoverStrategy(
        fast_period=args.fast,
        slow_period=args.slow,
        order_size=args.size,
    )
    return TradingEngine(config=config, data=data, strategy=strategy, broker=broker)


def _close_broker(broker: Optional[object]) -> None:
    if broker is None:
        return
    close = getattr(broker, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _run_holdings(cfg: Config) -> int:
    data = MultiMarketDataProvider()
    broker = make_broker(cfg, data)
    try:
        trader = DayTrader(config=cfg, broker=broker, data_provider=data)
        summary = trader.get_holdings()
        print(format_portfolio_table(summary))
        return 0
    finally:
        _close_broker(broker)


def _run_scan(cfg: Config, label: str) -> int:
    data = MultiMarketDataProvider()
    broker = make_broker(cfg, data)
    try:
        trader = DayTrader(config=cfg, broker=broker, data_provider=data)
        snap = trader.run_scan(label=label)
        title = (
            f"급등주 TOP {len(snap.stocks)} [{snap.label}] "
            f"({snap.scanned_at.strftime('%Y-%m-%d %H:%M:%S %Z')})"
        )
        print(format_screener_table(snap.stocks, title=title))
        return 0
    finally:
        _close_broker(broker)


def _run_daytrade(cfg: Config, run_once: bool, enable_tg_bot: bool = False) -> int:
    data = MultiMarketDataProvider()
    broker = make_broker(cfg, data)
    trader = DayTrader(config=cfg, broker=broker, data_provider=data)
    tg_bot: Optional[TelegramCommandBot] = None
    if enable_tg_bot and cfg.telegram_bot_token:
        tg_bot = TelegramCommandBot(
            daytrader=trader,
            bot_token=cfg.telegram_bot_token,
            allowed_chat_ids=cfg.telegram_allowed_chat_ids,
        )
        tg_bot.start()
    log = get_logger()
    log.info(
        "DayTrader 시작 | broker=%s dry_run=%s scans=%s 오전종료=%s 오후매수=%s~%s 분할=%s 사전분석=%s TP=+%.1f%% SL=-%.1f%%(분석:%s)/하드=-%.1f%% 청산=%s",
        cfg.broker,
        cfg.dry_run,
        cfg.scan_times,
        cfg.morning_exit_time or "OFF",
        cfg.afternoon_buy_time or "OFF",
        cfg.afternoon_buy_end_time or cfg.liquidation_time,
        f"ON({int(cfg.split_first_ratio*100)}%)" if cfg.split_buy_enabled else "OFF",
        cfg.evening_prep_time or "OFF",
        cfg.take_profit_pct * 100,
        cfg.stop_loss_pct * 100,
        "ON" if cfg.stop_loss_analysis_enabled else "OFF",
        cfg.hard_stop_loss_pct * 100,
        cfg.liquidation_time,
    )
    stop_event = threading.Event()

    def _handle_stop(signum: int, _frame: object) -> None:
        log.info("DayTrader 종료 시그널 수신 (signal=%s)", signum)
        stop_event.set()

    prev_sigterm = None
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.signal(signal.SIGTERM, _handle_stop)

    try:
        if run_once:
            res = trader.tick(allow_weekends=True)
            print(f"[tick] {res['time']} -> actions={res['actions']}")
            print(format_portfolio_table(trader.get_holdings()))
            return 0

        interval = max(2, int(cfg.monitor_interval_seconds))
        while not stop_event.is_set():
            res = trader.tick()
            if res["actions"]:
                log.info("Tick %s -> %s", res["time"], res["actions"])
            stop_event.wait(interval)
        return 0
    except KeyboardInterrupt:
        log.info("DayTrader 사용자 중지 (Ctrl+C)")
        return 0
    finally:
        if prev_sigterm is not None and hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, prev_sigterm)
        if tg_bot is not None:
            tg_bot.stop()
        trader.stop_scheduler()
        _close_broker(broker)


def _run_sma(args: argparse.Namespace) -> int:
    if not args.symbols:
        print("Error: --symbols is required for --mode sma", file=sys.stderr)
        return 2
    engine = build_engine(args)
    try:
        reports = engine.run(cycles=args.cycles, interval_seconds=args.cycle_interval)
    finally:
        _close_broker(engine.broker)

    print("\n" + "=" * 60)
    for i, report in enumerate(reports, start=1):
        print(f"--- Cycle {i} ---")
        print(report.summary())
    return 0


def main(argv=None) -> int:
    args = parse_args(argv)
    get_logger().setLevel(logging.DEBUG if args.verbose else logging.INFO)

    try:
        if args.mode == "sma":
            return _run_sma(args)
        cfg = build_config(args)
        if args.mode == "holdings":
            return _run_holdings(cfg)
        if args.mode == "scan":
            return _run_scan(cfg, label=args.scan_label)
        if args.mode == "daytrade":
            return _run_daytrade(cfg, run_once=args.run_once, enable_tg_bot=args.telegram_bot)
    except Exception as exc:
        print(f"Run failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
