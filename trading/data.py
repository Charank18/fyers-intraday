"""Candle loading: Fyers history, local CSV cache, and a clearly-labelled
synthetic generator used only for exercising the machinery without credentials.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

import numpy as np
import pandas as pd

from .config import IST, AppConfig

CANDLE_COLUMNS = ["open", "high", "low", "close", "volume"]
MAX_DAYS_PER_REQUEST = 100


# --------------------------------------------------------------------------- #
# Fyers
# --------------------------------------------------------------------------- #
def _chunks(start: dt.date, end: dt.date, days: int = MAX_DAYS_PER_REQUEST):
    cursor = start
    while cursor <= end:
        chunk_end = min(cursor + dt.timedelta(days=days - 1), end)
        yield cursor, chunk_end
        cursor = chunk_end + dt.timedelta(days=1)


def fetch_history(
    client,
    symbol: str,
    resolution: str,
    start: dt.date,
    end: dt.date,
) -> pd.DataFrame:
    """Fetch candles in <=100-day chunks (Fyers intraday limit) and concatenate."""
    rows: List[list] = []
    for chunk_start, chunk_end in _chunks(start, end):
        begin = dt.datetime.combine(chunk_start, dt.time(0, 0), tzinfo=IST)
        finish = dt.datetime.combine(chunk_end, dt.time(23, 59), tzinfo=IST)
        rows.extend(client.history(symbol, resolution, begin, finish))

    if not rows:
        return pd.DataFrame(columns=CANDLE_COLUMNS)

    frame = pd.DataFrame(
        [row[:6] for row in rows],
        columns=["epoch", "open", "high", "low", "close", "volume"],
    )
    frame["timestamp"] = pd.to_datetime(frame["epoch"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
    frame = frame.drop(columns=["epoch"]).set_index("timestamp").sort_index()
    frame = frame[~frame.index.duplicated(keep="last")]
    return frame.astype(float)


def cache_path(config: AppConfig, symbol: str, resolution: str) -> Path:
    safe = symbol.replace(":", "_")
    return Path(config.data_dir) / f"{safe}_{resolution}.csv"


def load_range(
    config: AppConfig,
    client,
    symbols: Sequence[str],
    resolution: str,
    start: dt.date,
    end: dt.date,
    use_cache: bool = True,
) -> Dict[str, pd.DataFrame]:
    out: Dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        path = cache_path(config, symbol, resolution)
        if use_cache and path.exists():
            frame = pd.read_csv(path, index_col="timestamp", parse_dates=True)
            frame.index = pd.to_datetime(frame.index, utc=True).tz_convert("Asia/Kolkata")
            out[symbol] = frame[CANDLE_COLUMNS].astype(float)
            continue
        frame = fetch_history(client, symbol, resolution, start, end)
        if use_cache and not frame.empty:
            path.parent.mkdir(parents=True, exist_ok=True)
            frame.to_csv(path)
        out[symbol] = frame
    return out


def read_csv_dir(directory: str | Path, resolution: str = "5") -> Dict[str, pd.DataFrame]:
    """Load ``SYMBOL.csv`` files (columns: timestamp, open, high, low, close, volume)."""
    frames: Dict[str, pd.DataFrame] = {}
    for path in sorted(Path(directory).glob("*.csv")):
        frame = pd.read_csv(path)
        if "timestamp" in frame.columns:
            frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True).dt.tz_convert("Asia/Kolkata")
            frame = frame.set_index("timestamp")
        else:
            frame.index = pd.to_datetime(frame.index, utc=True).tz_convert("Asia/Kolkata")
        frame.index.name = "timestamp"
        frames[path.stem] = frame[CANDLE_COLUMNS].astype(float).sort_index()
    return frames


def filter_sessions(frame: pd.DataFrame, start: dt.time, end: dt.time) -> pd.DataFrame:
    if frame.empty:
        return frame
    times = frame.index.time
    return frame[(times >= start) & (times < end)]


# --------------------------------------------------------------------------- #
# synthetic data (no credentials needed)
# --------------------------------------------------------------------------- #
def synthetic_candles(
    symbols: Sequence[str] = ("NSE:DEMO-EQ",),
    days: int = 45,
    seed: int = 11,
    end_date: Optional[dt.date] = None,
    start_price: float = 1000.0,
    bar_minutes: int = 5,
    bars_per_day: int = 75,
) -> Dict[str, pd.DataFrame]:
    """Random-walk OHLCV data for demos and tests.

    This is **not market data**. It exists so the backtest and live loop can be
    exercised end to end without a Fyers token. Results on it say nothing about
    live performance.
    """
    end_date = end_date or dt.date(2026, 3, 31)
    sessions = pd.bdate_range(end=pd.Timestamp(end_date), periods=days)
    out: Dict[str, pd.DataFrame] = {}
    master = np.random.default_rng(seed)

    for offset, symbol in enumerate(symbols):
        rng = np.random.default_rng(int(master.integers(0, 10_000)) + offset)
        rows = []
        price = start_price * (1.0 + 0.1 * offset)

        for session in sessions:
            session_start = pd.Timestamp(
                dt.datetime.combine(session.date(), dt.time(9, 15)), tz="Asia/Kolkata"
            )
            # Each day gets a bias and shock persistence, so breakouts sometimes
            # run and sometimes fail. Still random: no real edge is implied.
            bias = rng.normal(0, 0.0011)
            vol = rng.uniform(0.0006, 0.0015)
            shock = 0.0
            for bar in range(bars_per_day):
                stamp = session_start + pd.Timedelta(minutes=bar * bar_minutes)
                shock = bias / 18.0 + 0.32 * shock + rng.normal(0, vol)
                open_price = price
                close_price = max(1.0, open_price * (1.0 + shock))
                wick = abs(rng.normal(0, vol * 0.7)) * open_price
                high = max(open_price, close_price) + wick
                low = min(open_price, close_price) - wick
                # Volume expands with the size of the move, as it does in reality.
                volume = float(
                    max(5_000.0, rng.normal(90_000, 25_000) * (1.0 + 6.0 * abs(shock) / vol))
                )
                rows.append([stamp, open_price, high, low, close_price, volume])
                price = close_price

        frame = pd.DataFrame(rows, columns=["timestamp"] + CANDLE_COLUMNS).set_index("timestamp")
        out[symbol] = frame.astype(float)
    return out
