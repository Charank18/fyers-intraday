"""Opening-range breakout with VWAP + trend filters.

The rules are deliberately simple, fully specified and lookahead-free:

1.  The first ``opening_range_minutes`` of the session define a high/low box.
    The box must be wide enough to pay for costs (``min_range_pct``) but not so
    wide that the stop is unusable (``max_range_pct``).
2.  A trade needs a *close* outside the box in the direction of the trend
    (``ema_fast`` above ``ema_slow``) and on the correct side of session VWAP,
    with volume above its recent average.
3.  In backtests the entry is the **next bar's open** after that close. In live
    trading the entry is the current price once the bar has closed. Either way
    the decision uses only information available at that moment.
4.  Stop is ``atr_stop_mult`` x ATR from entry, target is
    ``target_r_multiple`` x the initial risk. The stop moves to break-even once
    the trade is ``breakeven_at_r`` R in profit.
5.  Anything still open at ``square_off`` is closed. Nothing is carried
    overnight: this is an intraday (MIS) system only.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Optional

import pandas as pd

from .config import IST, SessionConfig, StrategyConfig
from .indicators import (
    atr,
    ema,
    opening_range,
    range_pct,
    rolling_volume_average,
    session_vwap,
)

REQUIRED_COLUMNS = ("open", "high", "low", "close", "volume")


@dataclass(frozen=True)
class Signal:
    symbol: str
    side: int  # +1 long, -1 short
    entry_price: float
    stop: float
    target: float
    reason: str

    @property
    def risk_per_share(self) -> float:
        return abs(self.entry_price - self.stop)


class ORBStrategy:
    def __init__(self, config: StrategyConfig, session: SessionConfig):
        self.config = config
        self.session = session

    # ------------------------------------------------------------------ #
    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Attach every column the strategy needs. Never mutates the input."""
        missing = [c for c in REQUIRED_COLUMNS if c not in frame.columns]
        if missing:
            raise ValueError(f"candle frame is missing columns: {missing}")
        if not isinstance(frame.index, pd.DatetimeIndex):
            raise ValueError("candle frame must be indexed by datetime")
        if not frame.index.is_monotonic_increasing:
            frame = frame.sort_index()

        out = frame[list(REQUIRED_COLUMNS)].astype(float).copy()
        cfg = self.config

        out["ema_fast"] = ema(out["close"], cfg.ema_fast)
        out["ema_slow"] = ema(out["close"], cfg.ema_slow)
        out["atr"] = atr(out, cfg.atr_period)
        out["vwap"] = session_vwap(out)
        out["vol_avg"] = rolling_volume_average(out, cfg.volume_lookback)

        or_high, or_low, ready = opening_range(out, cfg.range_bars)
        out["or_high"] = or_high
        out["or_low"] = or_low
        out["or_ready"] = ready
        out["or_width_pct"] = range_pct(or_high, or_low)
        return out

    # ------------------------------------------------------------------ #
    def entry_signal(
        self,
        frame: pd.DataFrame,
        index: int,
        symbol: str,
        entry_price: Optional[float] = None,
        at_time: Optional[dt.datetime] = None,
    ) -> Optional[Signal]:
        """Signal to enter at ``frame.open[index]`` (backtest) or now (live).

        Only bars strictly before the decision bar are inspected, so the same
        call is valid in both modes. Pass ``entry_price``/``at_time`` for live
        trading; leave them out to use the next bar's open.
        """
        live = entry_price is not None
        prev_index = len(frame) - 1 if live else index - 1
        if prev_index < 1:
            return None

        cfg = self.config
        prev = frame.iloc[prev_index]
        before = frame.iloc[prev_index - 1]

        if not bool(prev.get("or_ready", False)):
            return None
        if pd.isna(prev["atr"]) or prev["atr"] <= 0:
            return None
        if pd.isna(prev["vwap"]) or pd.isna(prev["or_high"]) or pd.isna(prev["or_low"]):
            return None
        if cfg.min_range_pct and not (prev["or_width_pct"] >= cfg.min_range_pct):
            return None
        if cfg.max_range_pct and not (prev["or_width_pct"] <= cfg.max_range_pct):
            return None

        if live:
            stamp = at_time or dt.datetime.now(IST)
            entry = float(entry_price)
        else:
            if index >= len(frame):
                return None
            stamp = frame.index[index]
            entry = float(frame["open"].iloc[index])

        if not (self.session.entry_start <= stamp.time() < self.session.entry_cutoff):
            return None
        if entry <= 0:
            return None

        volume_ok = (
            not pd.isna(prev["vol_avg"])
            and prev["vol_avg"] > 0
            and prev["volume"] >= prev["vol_avg"] * cfg.volume_multiple
        )
        trend_up = prev["ema_fast"] > prev["ema_slow"]
        trend_down = prev["ema_fast"] < prev["ema_slow"]
        atr_value = float(prev["atr"])

        # ---- long breakout ----
        broke_up = prev["close"] > prev["or_high"] >= before["close"]
        if broke_up and volume_ok and trend_up and prev["close"] > prev["vwap"]:
            stop = entry - atr_value * cfg.atr_stop_mult
            risk = entry - stop
            if risk > 0 and stop < entry:
                return Signal(
                    symbol=symbol,
                    side=1,
                    entry_price=entry,
                    stop=round(stop, 2),
                    target=round(entry + risk * cfg.target_r_multiple, 2),
                    reason=f"ORB long > {prev['or_high']:.2f}, VWAP {prev['vwap']:.2f}",
                )

        # ---- short breakout ----
        if cfg.allow_short:
            broke_down = prev["close"] < prev["or_low"] <= before["close"]
            if broke_down and volume_ok and trend_down and prev["close"] < prev["vwap"]:
                stop = entry + atr_value * cfg.atr_stop_mult
                risk = stop - entry
                if risk > 0 and stop > entry:
                    return Signal(
                        symbol=symbol,
                        side=-1,
                        entry_price=entry,
                        stop=round(stop, 2),
                        target=round(entry - risk * cfg.target_r_multiple, 2),
                        reason=f"ORB short < {prev['or_low']:.2f}, VWAP {prev['vwap']:.2f}",
                    )
        return None
