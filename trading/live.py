"""Intraday trading engine.

Two execution modes share exactly the same decision code:

``paper``
    Live market data, simulated fills. No order ever reaches the broker. Use
    this for at least a few weeks before risking money.

``live``
    Real ``INTRADAY`` orders through Fyers. Requires an explicit ``--yes`` flag
    and a fresh access token. A protective SL-M order is placed immediately
    after every entry fill.

The loop polls closed candles over REST once per candle (well inside Fyers'
rate limits), so it survives network blips without a websocket dependency.
"""

from __future__ import annotations

import csv
import datetime as dt
import time
from pathlib import Path
from typing import Dict, Optional

import pandas as pd

from .config import IST, AppConfig
from .data import fetch_history
from .fyers_api import FyersClient, FyersError, round_to_tick
from .portfolio import Portfolio, Trade
from .risk import RiskManager
from .strategy import ORBStrategy, Signal


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def next_bar_close(now: dt.datetime, minutes: int) -> dt.datetime:
    """Next candle boundary after ``now``, aligned to the 09:15 session open."""
    base = now.replace(hour=9, minute=15, second=0, microsecond=0)
    if now < base:
        return base
    elapsed = int((now - base).total_seconds() // 60)
    step = (elapsed // minutes + 1) * minutes
    return base + dt.timedelta(minutes=step)


class LiveTrader:
    def __init__(self, config: AppConfig, client: Optional[FyersClient] = None, live: bool = False):
        self.config = config
        self.live = live
        self.strategy = ORBStrategy(config.strategy, config.session)
        self.portfolio = Portfolio(
            capital=config.capital,
            costs=config.costs.to_model(),
            max_open_positions=config.risk.max_open_positions,
            leverage=config.risk.intraday_leverage,
        )
        self.risk = RiskManager(config.risk, config.capital)
        self.client = client
        self.order_ids: Dict[str, str] = {}
        self.state_dir = Path("state")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.state_dir / f"session_{now_ist():%Y%m%d}.log"

    # ------------------------------------------------------------------ #
    def log(self, message: str) -> None:
        line = f"[{now_ist():%Y-%m-%d %H:%M:%S}] {message}"
        print(line, flush=True)
        with open(self.log_path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def _fetch(self, symbol: str, start: dt.datetime, end: dt.datetime) -> pd.DataFrame:
        candles = fetch_history_for_window(self.client, symbol, start, end, self.config.strategy.candle_minutes)
        return candles

    # ------------------------------------------------------------------ #
    def warmup(self, symbols) -> Dict[str, pd.DataFrame]:
        today = now_ist().date()
        start = today - dt.timedelta(days=self.config.session.warmup_days)
        frames: Dict[str, pd.DataFrame] = {}
        for symbol in symbols:
            frame = fetch_history(
                self.client, symbol, str(self.config.strategy.candle_minutes), start, today
            )
            frames[symbol] = frame
            self.log(f"warmup {symbol}: {len(frame)} candles")
        return frames

    def run(self, symbols) -> None:
        if self.client is None:
            raise RuntimeError("a FyersClient is required to run the live/paper loop")
        mode = "LIVE (real money)" if self.live else "PAPER"
        self.log(f"starting {mode} session on {len(symbols)} symbols, capital {self.config.capital:,.2f}")

        while True:
            current = now_ist()
            if current.time() >= self.config.session.square_off:
                self.log("square-off time reached")
                self.square_off_all()
                self.log(f"session finished. realized P&L: {self.portfolio.realized_pnl:,.2f}")
                return
            if current.time() < self.config.session.entry_start - dt.timedelta(minutes=15):
                wait = (dt.datetime.combine(current.date(), dt.time(9, 5), IST) - current).total_seconds()
                if wait > 0:
                    time.sleep(min(wait, 300))
                    continue

            boundary = next_bar_close(current, self.config.strategy.candle_minutes)
            sleep_for = (boundary - now_ist()).total_seconds() + 5.0
            if sleep_for > 0:
                time.sleep(min(sleep_for, 330))
            self.tick(symbols)

    # ------------------------------------------------------------------ #
    def tick(self, symbols) -> None:
        current = now_ist()
        session_start = current.replace(hour=9, minute=15, second=0, microsecond=0)
        frames: Dict[str, pd.DataFrame] = {}
        last_prices: Dict[str, float] = {}

        for symbol in symbols:
            try:
                raw = self._fetch(symbol, session_start, current - dt.timedelta(minutes=1))
            except FyersError as exc:
                self.log(f"data error {symbol}: {exc}")
                continue
            if raw.empty:
                continue
            prepared = self.strategy.prepare(raw)
            frames[symbol] = prepared
            last_prices[symbol] = float(prepared["close"].iloc[-1])

        if not frames:
            return

        for symbol, frame in frames.items():
            self._manage(symbol, frame, current)

        if len(self.portfolio.positions) >= self.config.risk.max_open_positions:
            return
        allowed, reason = self.risk.can_trade()
        if not allowed:
            return

        for symbol, frame in frames.items():
            price = last_prices.get(symbol)
            if price is None:
                continue
            signal = self.strategy.entry_signal(
                frame, len(frame), symbol, entry_price=price, at_time=current
            )
            if signal is None:
                continue
            qty = self.risk.size_position(signal.entry_price, signal.stop, self.portfolio.equity)
            if qty <= 0:
                continue
            self._enter(signal, qty, current)
            break

    # ------------------------------------------------------------------ #
    def _manage(self, symbol: str, frame: pd.DataFrame, current: dt.datetime) -> None:
        position = self.portfolio.positions.get(symbol)
        if position is None or frame.empty:
            return
        bar = frame.iloc[-1]
        side = position.side

        stop_hit = bar["low"] <= position.stop if side > 0 else bar["high"] >= position.stop
        target_hit = bar["high"] >= position.target if side > 0 else bar["low"] <= position.target

        if stop_hit:
            self._exit(symbol, float(position.stop), current, "stop")
            return
        if target_hit:
            self._exit(symbol, float(position.target), current, "target")
            return

        if not position.be_moved and self.config.strategy.breakeven_at_r > 0:
            favourable = (
                bar["high"] - position.entry_price if side > 0 else position.entry_price - bar["low"]
            )
            if favourable >= position.initial_risk * self.config.strategy.breakeven_at_r:
                position.stop = (
                    max(position.stop, position.entry_price)
                    if side > 0
                    else min(position.stop, position.entry_price)
                )
                position.be_moved = True
                self.log(f"{symbol}: stop moved to break-even {position.stop:.2f}")

        if self.config.strategy.exit_on_vwap_loss and position.be_moved:
            vwap = bar.get("vwap")
            if vwap is not None and not pd.isna(vwap):
                if (side > 0 and bar["close"] < vwap) or (side < 0 and bar["close"] > vwap):
                    self._exit(symbol, float(bar["close"]), current, "vwap_loss")
                    return

        if current.time() >= self.config.session.square_off:
            self._exit(symbol, float(bar["close"]), current, "square_off")

    def _enter(self, signal: Signal, qty: int, current: dt.datetime) -> None:
        if self.live:
            if self.client is None:
                raise RuntimeError("live mode needs a FyersClient")
            order_id = self.client.place_market_order(signal.symbol, qty, signal.side)
            self.order_ids[signal.symbol] = order_id
            self.log(f"LIVE entry {signal.symbol} {'BUY' if signal.side > 0 else 'SELL'} {qty} id={order_id}")
            stop_id = self.client.place_stop_order(
                signal.symbol, qty, -signal.side, round_to_tick(signal.stop)
            )
            self.order_ids[f"{signal.symbol}:stop"] = stop_id
            self.log(f"LIVE protective SL-M {signal.stop:.2f} id={stop_id}")

        position = self.portfolio.open(signal, qty, current)
        if position is None:
            self.log(f"{signal.symbol}: entry skipped by exposure cap")
            return
        self.log(
            f"{'LIVE' if self.live else 'PAPER'} entry {signal.symbol} "
            f"{'LONG' if signal.side > 0 else 'SHORT'} {qty} @ {position.entry_price:.2f} "
            f"stop {position.stop:.2f} target {position.target:.2f} | {signal.reason}"
        )

    def _exit(self, symbol: str, price: float, current: dt.datetime, reason: str) -> None:
        position = self.portfolio.positions.get(symbol)
        if position is None:
            return

        if self.live and self.client is not None:
            stop_id = self.order_ids.pop(f"{symbol}:stop", None)
            if stop_id:
                try:
                    self.client.cancel_order(stop_id)
                except FyersError as exc:
                    self.log(f"cancel stop failed for {symbol} ({exc}); check the order book")
            exit_side = -position.side
            order_id = self.client.place_market_order(symbol, position.qty, exit_side)
            self.log(f"LIVE exit {symbol} {'SELL' if exit_side < 0 else 'BUY'} {position.qty} id={order_id}")

        trade = self.portfolio.close(symbol, price, current, reason)
        if trade:
            self.risk.record_trade(trade.net)
            self.log(
                f"exit {symbol} {reason} @ {trade.exit_price:.2f} net {trade.net:,.2f} "
                f"({trade.r_multiple:+.2f}R) | day P&L {self.risk.state.realized:,.2f}"
            )
            self._append_trade(trade)
            if self.risk.state.halted:
                self.log(f"risk halt: {self.risk.state.halt_reason}")

    def square_off_all(self) -> None:
        current = now_ist()
        for symbol, position in list(self.portfolio.positions.items()):
            self._exit(symbol, position.entry_price, current, "shutdown")

    def _append_trade(self, trade: Trade) -> None:
        path = self.state_dir / f"trades_{now_ist():%Y%m%d}.csv"
        new_file = not path.exists()
        with open(path, "a", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(trade.as_dict().keys()))
            if new_file:
                writer.writeheader()
            writer.writerow(trade.as_dict())


def fetch_history_for_window(
    client: FyersClient, symbol: str, start: dt.datetime, end: dt.datetime, minutes: int
) -> pd.DataFrame:
    """Intraday candles for a specific window (epoch-based, so today works)."""
    rows = client.history(symbol, str(minutes), start, end)
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    frame = pd.DataFrame(
        [row[:6] for row in rows], columns=["epoch", "open", "high", "low", "close", "volume"]
    )
    frame["timestamp"] = pd.to_datetime(frame["epoch"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
    return frame.drop(columns=["epoch"]).set_index("timestamp").sort_index().astype(float)
