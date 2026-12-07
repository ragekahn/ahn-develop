"""Risk management: validate and size orders before they reach a broker."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional

from .config import Config
from .logger import get_logger
from .models import AccountState, Order, Side


@dataclass
class RiskDecision:
    """Outcome of a risk check.

    ``approved``  -> the (possibly resized) order may be sent.
    ``rejected``  -> do not send; ``reason`` explains why.
    """

    approved: bool
    order: Optional[Order] = None
    reason: str = ""


class RiskManager:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.log = get_logger()

    def _usable_cash(self, cash: float) -> float:
        """Return orderable cash after reserving a tiny fee/margin buffer."""
        if cash <= 0:
            return 0.0
        buf = max(0.0, min(0.05, float(getattr(self.config, "cash_fee_buffer_pct", 0.002) or 0.0)))
        return max(0.0, float(cash) * (1.0 - buf))

    def evaluate(
        self,
        order: Order,
        account: AccountState,
        positions: Dict[str, object],
    ) -> RiskDecision:
        symbol = order.symbol
        position = positions.get(symbol)
        position_qty = int(getattr(position, "quantity", 0)) if position else 0

        # --- reject if no sensible price is available --------------------
        # (The broker fills at the latest close; we use it here for sizing.)
        price = self._last_close(account, order)
        if price is None or price <= 0:
            return RiskDecision(False, reason="no price available for sizing")

        notional = price * order.quantity

        # --- SELL guard: can't sell what we don't hold -------------------
        if order.side is Side.SELL and position_qty < order.quantity:
            if position_qty == 0:
                return RiskDecision(
                    False, reason=f"no position in {symbol} to sell"
                )
            order.quantity = position_qty  # sell all we do hold
            notional = price * order.quantity

        # --- BUY guard: max open positions ------------------------------
        if order.side is Side.BUY and position_qty == 0:
            open_positions = sum(
                1 for p in positions.values() if int(getattr(p, "quantity", 0)) > 0
            )
            if self.config.max_positions > 0 and open_positions >= self.config.max_positions:
                return RiskDecision(
                    False,
                    reason=(
                        f"max_positions={self.config.max_positions} reached "
                        f"(holding {open_positions})"
                    ),
                )

        # --- BUY guard: max per-symbol exposure (% of equity) -----------
        if (
            order.side is Side.BUY
            and self.config.max_position_pct > 0
            and account.equity > 0
        ):
            max_symbol_value = account.equity * self.config.max_position_pct
            current_value = position_qty * price
            remaining_room = max_symbol_value - current_value
            if remaining_room < price:
                return RiskDecision(
                    False,
                    reason=(
                        f"max_position_pct={self.config.max_position_pct:.0%} "
                        f"reached for {symbol}"
                    ),
                )
            if notional > remaining_room:
                scaled = int(remaining_room // price)
                self.log.info(
                    "Capping %s BUY size %s -> %s (max_position_pct)",
                    symbol, order.quantity, scaled,
                )
                order.quantity = scaled
                notional = price * scaled

        # --- BUY guard: max order notional -------------------------------
        order_cap = getattr(order, "_max_order_value", None)
        max_notional = order_cap if (order_cap is not None and order_cap > 0) else self.config.max_order_value
        if order.side is Side.BUY and max_notional and notional > max_notional:
            scaled = int(max_notional // price)
            if scaled <= 0:
                return RiskDecision(
                    False,
                    reason=f"max_order_value={max_notional} too small for {symbol}",
                )
            self.log.info(
                "Capping %s BUY size %s -> %s (max_order_value)",
                symbol, order.quantity, scaled,
            )
            order.quantity = scaled
            notional = price * scaled

        # --- BUY guard: cash availability -------------------------------
        usable_cash = self._usable_cash(account.cash)
        if order.side is Side.BUY and notional > usable_cash:
            affordable = int(usable_cash // price)
            if affordable <= 0:
                return RiskDecision(False, reason="insufficient cash")
            self.log.info(
                "Capping %s BUY size %s -> %s (cash)",
                symbol, order.quantity, affordable,
            )
            order.quantity = affordable

        return RiskDecision(True, order=order)

    def calculate_buy_quantity(
        self,
        price: float,
        account: AccountState,
        slots: int = 1,
        max_order_value: Optional[float] = None,
    ) -> int:
        """Compute share count for a new BUY order respecting budget & caps."""
        if price <= 0 or account.cash <= 0:
            return 0
        slots = max(1, int(slots))
        budget = self._usable_cash(account.cash) / slots
        if self.config.max_position_pct > 0 and account.equity > 0:
            budget = min(budget, account.equity * self.config.max_position_pct)
        effective_cap = (
            max_order_value
            if (max_order_value is not None and max_order_value > 0)
            else self.config.max_order_value
        )
        if effective_cap:
            budget = min(budget, effective_cap)
        return max(0, int(budget // price))

    @staticmethod
    def _last_close(account: AccountState, order: Order) -> Optional[float]:
        # Order doesn't carry a fill price yet; the engine supplies the
        # latest close via a temporary attribute when it knows one.
        return getattr(order, "_reference_price", None)
