"""Indicator helpers.

Every function is vectorised and side-effect free so the same code path is used
by the backtester and the live loop. Session-anchored indicators (VWAP, opening
range) reset at the start of each trading day, which is what NSE intraday
strategies actually need.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def true_range(frame: pd.DataFrame) -> pd.Series:
    previous_close = frame["close"].shift(1)
    ranges = pd.concat(
        [
            frame["high"] - frame["low"],
            (frame["high"] - previous_close).abs(),
            (frame["low"] - previous_close).abs(),
        ],
        axis=1,
    )
    return ranges.max(axis=1)


def atr(frame: pd.DataFrame, period: int) -> pd.Series:
    """Wilder's ATR (RMA smoothing), the standard used by most charting tools."""
    return true_range(frame).ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def session_vwap(frame: pd.DataFrame) -> pd.Series:
    """Volume-weighted average price, reset every calendar day."""
    typical = (frame["high"] + frame["low"] + frame["close"]) / 3.0
    day = frame.index.normalize()
    pv = (typical * frame["volume"]).groupby(day).cumsum()
    volume = frame["volume"].groupby(day).cumsum()
    vwap = pv / volume.replace(0.0, np.nan)
    return vwap


def opening_range(
    frame: pd.DataFrame, bars: int
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Opening range high/low, available only after ``bars`` bars have closed.

    Returns ``(or_high, or_low, ready)``. ``ready`` is False for the bars that
    make up the range itself, so no signal can fire before the range exists.
    """
    day = frame.index.normalize()
    position = frame.groupby(day).cumcount()
    in_range = position < bars

    or_high = frame["high"].where(in_range).groupby(day).cummax()
    or_low = frame["low"].where(in_range).groupby(day).cummin()
    or_high = or_high.groupby(day).ffill()
    or_low = or_low.groupby(day).ffill()

    # The range is usable once its last bar has closed (position == bars - 1),
    # so a 09:15-09:25 range can be traded from the 09:30 bar onwards.
    formed = position >= bars - 1
    valid = or_high.notna() & or_low.notna() & (or_high > or_low)
    return or_high, or_low, (formed & valid)


def rolling_volume_average(frame: pd.DataFrame, lookback: int) -> pd.Series:
    return frame["volume"].shift(1).rolling(lookback, min_periods=max(2, lookback // 2)).mean()


def range_pct(or_high: pd.Series, or_low: pd.Series) -> pd.Series:
    return (or_high - or_low) / or_low.replace(0.0, np.nan) * 100.0
