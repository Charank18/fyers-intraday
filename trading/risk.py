"""Hard risk limits.

This module is the part that keeps a bad day from becoming a bad account. It is
intentionally boring and has no knowledge of strategies, prices or brokers:

* fixed fractional sizing (``risk_per_trade_pct`` of equity at risk per trade)
* an exposure cap, so MIS leverage can never be fully deployed by accident
* a daily loss limit that halts trading
* an optional daily profit target that banks the day and stops
* a trade-count cap and a hard square-off time (enforced by the engine)
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Optional, Tuple

from .config import RiskConfig


@dataclass
class RiskState:
    day: Optional[dt.date] = None
    trades: int = 0
    realized: float = 0.0
    halted: bool = False
    halt_reason: str = ""


class RiskManager:
    def __init__(self, config: RiskConfig, capital: float):
        self.config = config
        self.capital = capital
        self.state = RiskState()

    # ------------------------------------------------------------------ #
    def start_day(self, day: dt.date) -> None:
        if self.state.day != day:
            self.state = RiskState(day=day)

    def record_trade(self, net_pnl: float) -> None:
        self.state.trades += 1
        self.state.realized += net_pnl
        self._apply_limits()

    def _apply_limits(self) -> None:
        cfg = self.config
        loss_limit = -abs(cfg.daily_loss_limit_pct) / 100.0 * self.capital
        target = abs(cfg.daily_profit_target_pct) / 100.0 * self.capital

        if self.state.realized <= loss_limit:
            self.state.halted = True
            self.state.halt_reason = (
                f"daily loss limit hit ({self.state.realized:.2f} <= {loss_limit:.2f})"
            )
        elif target > 0 and self.state.realized >= target:
            self.state.halted = True
            self.state.halt_reason = (
                f"daily profit target reached ({self.state.realized:.2f} >= {target:.2f})"
            )
        elif self.state.trades >= cfg.max_trades_per_day:
            self.state.halted = True
            self.state.halt_reason = f"max trades per day reached ({cfg.max_trades_per_day})"

    # ------------------------------------------------------------------ #
    def can_trade(self) -> Tuple[bool, str]:
        if self.state.halted:
            return False, self.state.halt_reason or "halted"
        if self.state.trades >= self.config.max_trades_per_day:
            return False, "max trades per day reached"
        return True, ""

    def size_position(self, entry: float, stop: float, equity: float) -> int:
        """Shares such that a stop-out costs about ``risk_per_trade_pct`` equity."""
        risk_per_share = abs(entry - stop)
        if risk_per_share <= 0 or entry <= 0 or equity <= 0:
            return 0

        risk_budget = equity * self.config.risk_per_trade_pct / 100.0
        qty_by_risk = int(risk_budget // risk_per_share)

        max_notional = equity * self.config.intraday_leverage * self.config.max_position_pct / 100.0
        qty_by_exposure = int(max_notional // entry)

        return max(0, min(qty_by_risk, qty_by_exposure))

    def summary(self) -> dict:
        return {
            "day": str(self.state.day),
            "trades": self.state.trades,
            "realized": round(self.state.realized, 2),
            "halted": self.state.halted,
            "halt_reason": self.state.halt_reason,
        }
