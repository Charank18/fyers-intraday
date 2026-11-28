"""Event-driven backtester.

Design rules that keep the numbers honest:

* decisions use only closed candles (entry is the next bar's open)
* stops and targets are checked against the *bar* that follows, with gaps
  filled at the open rather than at the theoretical price
* if a bar touches both stop and target, the stop is assumed to fill first
* every round trip pays brokerage, STT, exchange, SEBI, stamp, GST and slippage
* all positions are squared off intraday; nothing is held overnight
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from .config import AppConfig
from .portfolio import Portfolio, Trade
from .risk import RiskManager
from .strategy import ORBStrategy


@dataclass
class BacktestResult:
    config: AppConfig
    trades: List[Trade]
    daily_equity: pd.Series
    metrics: Dict[str, float] = field(default_factory=dict)
    symbol_stats: Dict[str, dict] = field(default_factory=dict)

    def summary(self) -> str:
        m = self.metrics
        lines = [
            "=" * 62,
            " BACKTEST RESULT - historical simulation, not a forecast",
            "=" * 62,
            f" period                 {m.get('start', '')} -> {m.get('end', '')}",
            f" trading days           {int(m.get('days', 0))}",
            f" starting capital       {m.get('starting_capital', 0):>12,.2f}",
            f" ending equity          {m.get('ending_equity', 0):>12,.2f}",
            f" net P&L                {m.get('net_pnl', 0):>12,.2f}",
            f" total return           {m.get('total_return_pct', 0):>11.2f}%",
            f" CAGR-equivalent        {m.get('annualised_pct', 0):>11.2f}%",
            f" avg daily return       {m.get('avg_daily_pct', 0):>11.3f}%",
            f" best / worst day       {m.get('best_day_pct', 0):>6.2f}% / {m.get('worst_day_pct', 0):.2f}%",
            f" max drawdown           {m.get('max_drawdown_pct', 0):>11.2f}%",
            "-" * 62,
            f" trades                 {int(m.get('trades', 0)):>12}",
            f" win rate               {m.get('win_rate_pct', 0):>11.2f}%",
            f" profit factor          {m.get('profit_factor', 0):>12.2f}",
            f" expectancy / trade     {m.get('expectancy', 0):>12,.2f}",
            f" average R              {m.get('avg_r', 0):>12.2f}",
            f" total charges+slip     {m.get('total_charges', 0):>12,.2f}",
            f" days at or above +10%  {int(m.get('days_over_10pct', 0)):>12}",
            "=" * 62,
        ]
        return "\n".join(lines)

    def to_rows(self) -> List[dict]:
        return [t.as_dict() for t in self.trades]


def _max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    running_max = equity.cummax()
    drawdown = equity / running_max - 1.0
    return float(drawdown.min() * 100.0)


def _manage_position(
    portfolio: Portfolio,
    risk: RiskManager,
    symbol: str,
    row: pd.Series,
    timestamp,
    config: AppConfig,
) -> None:
    position = portfolio.positions.get(symbol)
    if position is None:
        return

    side = position.side
    stop_hit = row["low"] <= position.stop if side > 0 else row["high"] >= position.stop
    target_hit = row["high"] >= position.target if side > 0 else row["low"] <= position.target

    if stop_hit:
        gap_price = min(position.stop, row["open"]) if side > 0 else max(position.stop, row["open"])
        trade = portfolio.close(symbol, float(gap_price), timestamp, "stop")
        if trade:
            risk.record_trade(trade.net)
        return
    if target_hit:
        gap_price = max(position.target, row["open"]) if side > 0 else min(position.target, row["open"])
        trade = portfolio.close(symbol, float(gap_price), timestamp, "target")
        if trade:
            risk.record_trade(trade.net)
        return

    # Move the stop to break-even once the trade has earned it.
    if not position.be_moved and config.strategy.breakeven_at_r > 0:
        favourable = (
            row["high"] - position.entry_price if side > 0 else position.entry_price - row["low"]
        )
        if favourable >= position.initial_risk * config.strategy.breakeven_at_r:
            position.stop = (
                max(position.stop, position.entry_price)
                if side > 0
                else min(position.stop, position.entry_price)
            )
            position.be_moved = True

    # Trend invalidated: close back through VWAP after the stop was de-risked.
    if config.strategy.exit_on_vwap_loss and position.be_moved:
        vwap = row.get("vwap")
        if vwap is not None and not pd.isna(vwap):
            if (side > 0 and row["close"] < vwap) or (side < 0 and row["close"] > vwap):
                trade = portfolio.close(symbol, float(row["close"]), timestamp, "vwap_loss")
                if trade:
                    risk.record_trade(trade.net)
                return

    if timestamp.time() >= config.session.square_off:
        trade = portfolio.close(symbol, float(row["close"]), timestamp, "square_off")
        if trade:
            risk.record_trade(trade.net)


def run_backtest(
    config: AppConfig,
    data: Dict[str, pd.DataFrame],
    starting_capital: Optional[float] = None,
) -> BacktestResult:
    if not data:
        raise ValueError("no candle data supplied")

    strategy = ORBStrategy(config.strategy, config.session)
    prepared: Dict[str, pd.DataFrame] = {}
    for symbol, frame in data.items():
        if frame is None or frame.empty:
            continue
        prepared[symbol] = strategy.prepare(frame)
    if not prepared:
        raise ValueError("every supplied symbol had empty candle data")

    capital = float(starting_capital if starting_capital is not None else config.capital)
    portfolio = Portfolio(
        capital=capital,
        costs=config.costs.to_model(),
        max_open_positions=config.risk.max_open_positions,
        leverage=config.risk.intraday_leverage,
    )
    risk = RiskManager(config.risk, capital)

    # Pre-compute the trading calendar and per-symbol row lookups. Grouping by
    # ``index.date`` keeps the tz-aware index intact; comparing it to a naive
    # Timestamp would silently match nothing.
    days = sorted({ts.date() for frame in prepared.values() for ts in frame.index})
    index_lookup = {sym: {ts: i for i, ts in enumerate(f.index)} for sym, f in prepared.items()}
    day_slices: Dict[str, Dict[dt.date, pd.DataFrame]] = {
        sym: {day: group for day, group in frame.groupby(frame.index.date)}
        for sym, frame in prepared.items()
    }

    equity_points: List[tuple] = []
    symbols = list(prepared.keys())

    for day in days:
        risk.start_day(day)
        frames_today = {
            sym: day_slices[sym][day]
            for sym in symbols
            if not day_slices[sym][day].empty
        }
        if not frames_today:
            continue

        timestamps = sorted({ts for frame in frames_today.values() for ts in frame.index})

        for timestamp in timestamps:
            # 1) manage anything already open
            for sym in symbols:
                frame = frames_today.get(sym)
                if frame is None:
                    continue
                idx = index_lookup[sym].get(timestamp)
                if idx is None:
                    continue
                _manage_position(portfolio, risk, sym, prepared[sym].iloc[idx], timestamp, config)

            # 2) look for at most max_open_positions new entries
            if len(portfolio.positions) >= config.risk.max_open_positions:
                continue
            allowed, _ = risk.can_trade()
            if not allowed:
                continue

            for sym in symbols:
                frame = prepared[sym]
                idx = index_lookup[sym].get(timestamp)
                if idx is None:
                    continue
                signal = strategy.entry_signal(frame, idx, sym)
                if signal is None:
                    continue
                qty = risk.size_position(signal.entry_price, signal.stop, portfolio.equity)
                if qty <= 0:
                    continue
                if portfolio.open(signal, qty, timestamp) is not None:
                    # The entry bar itself can already take out the stop. Checking
                    # it here is pessimistic on purpose: a backtest that ignores
                    # this flatters every entry near a fast move.
                    _manage_position(
                        portfolio, risk, sym, prepared[sym].iloc[idx], timestamp, config
                    )
                    break

        # 3) safety net: nothing may survive the session
        for sym in list(portfolio.positions.keys()):
            frame = frames_today.get(sym)
            if frame is None or frame.empty:
                continue
            last = frame.iloc[-1]
            trade = portfolio.close(sym, float(last["close"]), frame.index[-1], "eod")
            if trade:
                risk.record_trade(trade.net)

        equity_points.append((pd.Timestamp(day), portfolio.equity))

    equity = pd.Series(
        {stamp: value for stamp, value in equity_points}, name="equity"
    ).sort_index()
    metrics = _compute_metrics(config, portfolio, equity, capital)
    symbol_stats = _symbol_stats(portfolio.trades)
    return BacktestResult(config=config, trades=portfolio.trades, daily_equity=equity,
                          metrics=metrics, symbol_stats=symbol_stats)


def _compute_metrics(
    config: AppConfig, portfolio: Portfolio, equity: pd.Series, capital: float
) -> Dict[str, float]:
    trades = portfolio.trades
    net = sum(t.net for t in trades)
    gross_profit = sum(t.net for t in trades if t.net > 0)
    gross_loss = abs(sum(t.net for t in trades if t.net <= 0))
    wins = [t for t in trades if t.net > 0]
    returns = equity.pct_change().dropna() if len(equity) > 1 else pd.Series(dtype=float)
    days = len(equity) or 1
    total_return = (equity.iloc[-1] / capital - 1.0) * 100.0 if len(equity) else 0.0
    annualised = ((equity.iloc[-1] / capital) ** (252.0 / days) - 1.0) * 100.0 if len(equity) and equity.iloc[-1] > 0 else 0.0
    sharpe = 0.0
    if len(returns) > 2 and returns.std(ddof=1) > 0:
        sharpe = float(returns.mean() / returns.std(ddof=1) * math.sqrt(252))

    return {
        "start": str(equity.index[0].date()) if len(equity) else "",
        "end": str(equity.index[-1].date()) if len(equity) else "",
        "days": days,
        "starting_capital": capital,
        "ending_equity": float(equity.iloc[-1]) if len(equity) else capital,
        "net_pnl": round(net, 2),
        "total_return_pct": round(total_return, 2),
        "annualised_pct": round(annualised, 2),
        "avg_daily_pct": round(float(returns.mean() * 100.0), 3) if len(returns) else 0.0,
        "best_day_pct": round(float(returns.max() * 100.0), 2) if len(returns) else 0.0,
        "worst_day_pct": round(float(returns.min() * 100.0), 2) if len(returns) else 0.0,
        "max_drawdown_pct": round(_max_drawdown(equity), 2),
        "sharpe": round(sharpe, 2),
        "trades": len(trades),
        "win_rate_pct": round(len(wins) / len(trades) * 100.0, 2) if trades else 0.0,
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss > 0 else (
            float("inf") if gross_profit > 0 else 0.0
        ),
        "expectancy": round(net / len(trades), 2) if trades else 0.0,
        "avg_r": round(float(np.mean([t.r_multiple for t in trades])), 2) if trades else 0.0,
        "total_charges": round(sum(t.charges for t in trades), 2),
        "avg_hold_minutes": round(
            float(np.mean([(t.exit_time - t.entry_time).total_seconds() / 60 for t in trades]),)
            if trades
            else 0.0,
            0,
        ),
        "days_over_10pct": int((returns >= 0.10).sum()) if len(returns) else 0,
        "cost_drag_pct": round(
            sum(t.charges for t in trades) / capital * 100.0, 2
        ),
    }


def _symbol_stats(trades: List[Trade]) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for trade in trades:
        row = out.setdefault(trade.symbol, {"trades": 0, "net": 0.0, "wins": 0})
        row["trades"] += 1
        row["net"] = round(row["net"] + trade.net, 2)
        if trade.is_win:
            row["wins"] += 1
    for row in out.values():
        row["win_rate_pct"] = round(row["wins"] / row["trades"] * 100.0, 1)
    return out
