"""Broker implementations & factory."""
from .base import Broker
from .kis import KISBroker
from .paper import PaperBroker
from .tossinvest import TossInvestBroker

__all__ = ["Broker", "KISBroker", "PaperBroker", "TossInvestBroker"]


def make_broker(config, data_provider=None):
    """Build the configured broker.

    ``data_provider`` is only needed for ``paper`` (to source reference
    prices). Real brokers get prices from the exchange.
    """
    name = (config.broker or "paper").strip().lower()

    if name == "paper":
        def _price(symbol: str):
            if data_provider is None:
                return None
            get_price = getattr(data_provider, "get_price", None)
            if callable(get_price):
                try:
                    p = get_price(symbol)
                    if p is not None and p > 0:
                        return float(p)
                except Exception:
                    pass
            try:
                bars = data_provider.get_bars(symbol, config.interval, 1)
                return bars[-1].close if bars else None
            except Exception:
                return None

        return PaperBroker(config.initial_cash, price_source=_price)

    if name == "ibkr":
        from .ibkr import IBKRBroker

        return IBKRBroker(
            host=config.ib_host,
            port=config.ib_port,
            client_id=config.ib_client_id,
        )

    if name == "kiwoom":
        from .kiwoom import KiwoomBroker

        return KiwoomBroker(
            account_id=config.kiwoom_account_id,
            account_pw=config.kiwoom_account_pw,
            trade_id=config.kiwoom_trade_id,
            trade_pw=config.kiwoom_trade_pw,
            server_ip=config.kiwoom_server_ip,
            server_port=config.kiwoom_server_port,
        )

    if name in ("kis", "koreainvestment", "hantoo"):
        return KISBroker(
            app_key=getattr(config, "kis_app_key", ""),
            app_secret=getattr(config, "kis_app_secret", ""),
            account_no=getattr(config, "kis_account_no", ""),
            account_prdt_cd=getattr(config, "kis_account_prdt_cd", "01"),
            is_mock=getattr(config, "kis_is_mock", True),
            token_cache_path=getattr(config, "kis_token_cache_path", ".kis_token_cache.json"),
        )

    if name in ("tossinvest", "toss", "tois"):
        return TossInvestBroker(
            client_id=getattr(config, "toss_client_id", "") or None,
            client_secret=getattr(config, "toss_client_secret", "") or None,
            base_url=getattr(config, "toss_base_url", "") or None,
            market=getattr(config, "toss_market", "KR") or "KR",
        )

    raise ValueError(f"Unknown broker: {config.broker!r}")
