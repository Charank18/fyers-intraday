"""Positions, fills and P&L. Shared by the backtester and paper trading."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .costs import CostModel
from .strategy import Signal


@dataclass
class OpenPosition:
    symbol: str
    side: int
    qty: int
    entry_price: float
    entry_time: object
    stop: float
    target: float
    initial_risk: float  # per share, at entry
    reason: str = ""
    be_moved: bool = False

    @property
    def notional(self) -> float:
        return abs(self.entry_price * self.qty)

    def unrealized(self, price: float) -> float:
        return (price - self.entry_price) * self.qty * self.side


@dataclass
class Trade:
    symbol: str
    side: int
    qty: int
    entry_time: object
    entry_price: float
    exit_time: object
    exit_price: float
    stop: float
    target: float
    reason: str
    gross: float
    charges: float
    net: float
    risk_amount: float
    r_multiple: float

    @property
    def is_win(self) -> bool:
        return self.net > 0

    def as_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "side": "LONG" if self.side > 0 else "SHORT",
            "qty": self.qty,
            "entry_time": str(self.entry_time),
            "entry_price": round(self.entry_price, 2),
            "exit_time": str(self.exit_time),
            "exit_price": round(self.exit_price, 2),
            "reason": self.reason,
            "gross": round(self.gross, 2),
            "charges": round(self.charges, 2),
            "net": round(self.net, 2),
            "r_multiple": round(self.r_multiple, 3),
        }


@dataclass
class Portfolio:
    capital: float
    costs: CostModel
    max_open_positions: int = 1
    leverage: float = 1.0
    positions: Dict[str, OpenPosition] = field(default_factory=dict)
    trades: List[Trade] = field(default_factory=list)
    realized_pnl: float = 0.0

    # ------------------------------------------------------------------ #
    @property
    def equity(self) -> float:
        return self.capital + self.realized_pnl

    @property
    def open_notional(self) -> float:
        return sum(p.notional for p in self.positions.values())

    def can_open(self, notional: float) -> bool:
        if len(self.positions) >= self.max_open_positions:
            return False
        return self.open_notional + notional <= self.capital * self.leverage * 1.0001

    def unrealized(self, prices: Dict[str, float]) -> float:
        total = 0.0
        for symbol, position in self.positions.items():
            price = prices.get(symbol)
            if price is None:
                continue
            total += position.unrealized(float(price))
        return total

    def mark_to_market(self, prices: Dict[str, float]) -> float:
        return self.equity + self.unrealized(prices)

    # ------------------------------------------------------------------ #
    def open(self, signal: Signal, qty: int, timestamp) -> Optional[OpenPosition]:
        if qty <= 0 or signal.symbol in self.positions:
            return None
        fill = self.costs.entry_fill(signal.entry_price, signal.side)
        notional = abs(fill * qty)
        if not self.can_open(notional):
            return None
        position = OpenPosition(
            symbol=signal.symbol,
            side=signal.side,
            qty=qty,
            entry_price=fill,
            entry_time=timestamp,
            stop=signal.stop,
            target=signal.target,
            initial_risk=abs(fill - signal.stop),
            reason=signal.reason,
        )
        self.positions[signal.symbol] = position
        return position

    def close(self, symbol: str, raw_price: float, timestamp, reason: str) -> Optional[Trade]:
        position = self.positions.pop(symbol, None)
        if position is None:
            return None

        exit_price = self.costs.exit_fill(raw_price, position.side)
        gross = (exit_price - position.entry_price) * position.qty * position.side

        if position.side > 0:
            buy_value, sell_value = position.entry_price * position.qty, exit_price * position.qty
        else:
            buy_value, sell_value = exit_price * position.qty, position.entry_price * position.qty
        charges = self.costs.charges(buy_value, sell_value).total
        net = gross - charges

        risk_amount = position.initial_risk * position.qty
        trade = Trade(
            symbol=position.symbol,
            side=position.side,
            qty=position.qty,
            entry_time=position.entry_time,
            entry_price=position.entry_price,
            exit_time=timestamp,
            exit_price=exit_price,
            stop=position.stop,
            target=position.target,
            reason=reason,
            gross=round(gross, 2),
            charges=round(charges, 2),
            net=round(net, 2),
            risk_amount=round(risk_amount, 2),
            r_multiple=round(net / risk_amount, 4) if risk_amount > 0 else 0.0,
        )
        self.trades.append(trade)
        self.realized_pnl += net
        return trade
