"""Typed configuration for the trading system.

Secrets are read from the environment first, then from the YAML file. Never
commit a config file that contains a real ``secret_key`` or ``access_token``.
"""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IST = dt.timezone(dt.timedelta(hours=5, minutes=30), name="IST")

DEFAULT_UNIVERSE = (
    "NSE:RELIANCE-EQ",
    "NSE:SBIN-EQ",
    "NSE:ICICIBANK-EQ",
    "NSE:AXISBANK-EQ",
    "NSE:INFY-EQ",
    "NSE:TATAMOTORS-EQ",
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _as_hhmm(value: Any, fallback: str) -> dt.time:
    """Parse "09:15", "9:15", 555 (YAML sexagesimal) or a datetime.time."""
    if isinstance(value, dt.time):
        return value
    if isinstance(value, int):
        # PyYAML resolves unquoted 09:15 as 555 (9*60 + 15).
        hours, minutes = divmod(value, 60)
        return dt.time(hours % 24, minutes % 60)
    if value is None:
        return _as_hhmm(fallback, fallback)
    text = str(value).strip().strip("'\"")
    parts = text.split(":")
    if len(parts) < 2:
        raise ValueError(f"cannot parse time-of-day: {value!r} (use 'HH:MM')")
    return dt.time(int(parts[0]), int(parts[1]))


def _env(*names: str) -> str:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value.strip()
    return ""


# --------------------------------------------------------------------------- #
# sections
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class FyersConfig:
    client_id: str
    secret_key: str
    redirect_uri: str = "https://trade.fyers.in/api-login/redirect-uri/index.html"
    access_token: str = ""
    log_path: str = "state/fyers.log"
    pin: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id and self.secret_key)


@dataclass(frozen=True)
class StrategyConfig:
    candle_minutes: int = 5
    opening_range_minutes: int = 15
    ema_fast: int = 9
    ema_slow: int = 21
    atr_period: int = 14
    atr_stop_mult: float = 1.0
    target_r_multiple: float = 1.8
    breakeven_at_r: float = 0.8
    volume_multiple: float = 1.2
    volume_lookback: int = 20
    min_range_pct: float = 0.15
    max_range_pct: float = 1.5
    allow_short: bool = True
    exit_on_vwap_loss: bool = True

    @property
    def range_bars(self) -> int:
        return max(1, self.opening_range_minutes // self.candle_minutes)


@dataclass(frozen=True)
class RiskConfig:
    risk_per_trade_pct: float = 0.5
    max_position_pct: float = 20.0
    daily_loss_limit_pct: float = 2.0
    daily_profit_target_pct: float = 3.0
    max_trades_per_day: int = 4
    max_open_positions: int = 1
    intraday_leverage: float = 5.0

    def validate(self) -> None:
        if not 0 < self.risk_per_trade_pct <= 3:
            raise ValueError("risk_per_trade_pct must be in (0, 3]")
        if not 0 < self.max_position_pct <= 100:
            raise ValueError("max_position_pct must be in (0, 100]")
        if not 0 < self.daily_loss_limit_pct <= 10:
            raise ValueError("daily_loss_limit_pct must be in (0, 10]")
        if self.max_trades_per_day < 1:
            raise ValueError("max_trades_per_day must be >= 1")
        if self.intraday_leverage < 1:
            raise ValueError("intraday_leverage must be >= 1")


@dataclass(frozen=True)
class SessionConfig:
    entry_start: dt.time = dt.time(9, 30)
    entry_cutoff: dt.time = dt.time(14, 30)
    square_off: dt.time = dt.time(15, 12)
    warmup_days: int = 15


@dataclass(frozen=True)
class CostConfig:
    brokerage_pct: float = 0.0003
    brokerage_cap: float = 20.0
    stt_sell_pct: float = 0.00025
    exchange_txn_pct: float = 0.0000297
    sebi_pct: float = 0.000001
    stamp_buy_pct: float = 0.00003
    gst_pct: float = 0.18
    slippage_bps: float = 2.0

    def to_model(self):
        """Build the runtime cost calculator from this config section."""
        from dataclasses import asdict

        from .costs import CostModel

        return CostModel(**asdict(self))


@dataclass(frozen=True)
class AppConfig:
    capital: float
    mode: str
    universe: Tuple[str, ...]
    fyers: FyersConfig
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    costs: CostConfig = field(default_factory=CostConfig)
    data_dir: str = "data/cache"

    def validate(self) -> None:
        if self.capital <= 0:
            raise ValueError("capital must be positive")
        if self.mode not in {"paper", "live"}:
            raise ValueError("mode must be 'paper' or 'live'")
        if not self.universe:
            raise ValueError("universe must contain at least one Fyers symbol")
        for symbol in self.universe:
            if ":" not in symbol or not symbol.upper().endswith("-EQ"):
                raise ValueError(
                    f"universe symbol {symbol!r} must look like 'NSE:RELIANCE-EQ'"
                )
        self.risk.validate()
        if self.session.square_off <= self.session.entry_start:
            raise ValueError("square_off must be after entry_start")
        if self.strategy.ema_fast >= self.strategy.ema_slow:
            raise ValueError("ema_fast must be shorter than ema_slow")
        if self.strategy.target_r_multiple <= 0:
            raise ValueError("target_r_multiple must be positive")


# --------------------------------------------------------------------------- #
# loader
# --------------------------------------------------------------------------- #
def _section(raw: Dict[str, Any], name: str) -> Dict[str, Any]:
    value = raw.get(name) or {}
    if not isinstance(value, dict):
        raise ValueError(f"config section {name!r} must be a mapping")
    return value


def load_config(path: Optional[str | Path] = None) -> AppConfig:
    """Load ``config.yaml`` (or ``$TRADING_CONFIG``) into a validated config."""
    candidate = Path(path or os.environ.get("TRADING_CONFIG") or PROJECT_ROOT / "config.yaml")
    raw: Dict[str, Any] = {}
    if candidate.exists():
        with open(candidate, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{candidate} must contain a YAML mapping")

    fyers_raw = _section(raw, "fyers")
    strategy_raw = _section(raw, "strategy")
    risk_raw = _section(raw, "risk")
    session_raw = _section(raw, "session")
    costs_raw = _section(raw, "costs")

    fyers = FyersConfig(
        client_id=_env("FYERS_CLIENT_ID") or str(fyers_raw.get("client_id") or ""),
        secret_key=_env("FYERS_SECRET_KEY") or str(fyers_raw.get("secret_key") or ""),
        redirect_uri=str(
            fyers_raw.get("redirect_uri")
            or "https://trade.fyers.in/api-login/redirect-uri/index.html"
        ),
        access_token=_env("FYERS_ACCESS_TOKEN") or str(fyers_raw.get("access_token") or ""),
        log_path=str(fyers_raw.get("log_path") or "state/fyers.log"),
        pin=_env("FYERS_PIN") or str(fyers_raw.get("pin") or ""),
    )

    universe_raw: Sequence[str] = raw.get("universe") or []
    if isinstance(universe_raw, str):
        universe_raw = [universe_raw]
    universe = tuple(str(s).strip().upper() for s in universe_raw if str(s).strip())
    if not universe and not candidate.exists():
        # No config file yet: this only exists so `backtest --demo` and `status`
        # work on a fresh clone. Create config.yaml for real use.
        universe = DEFAULT_UNIVERSE

    strategy = StrategyConfig(
        candle_minutes=int(strategy_raw.get("candle_minutes", 5)),
        opening_range_minutes=int(strategy_raw.get("opening_range_minutes", 15)),
        ema_fast=int(strategy_raw.get("ema_fast", 9)),
        ema_slow=int(strategy_raw.get("ema_slow", 21)),
        atr_period=int(strategy_raw.get("atr_period", 14)),
        atr_stop_mult=float(strategy_raw.get("atr_stop_mult", 1.0)),
        target_r_multiple=float(strategy_raw.get("target_r_multiple", 1.8)),
        breakeven_at_r=float(strategy_raw.get("breakeven_at_r", 0.8)),
        volume_multiple=float(strategy_raw.get("volume_multiple", 1.2)),
        volume_lookback=int(strategy_raw.get("volume_lookback", 20)),
        min_range_pct=float(strategy_raw.get("min_range_pct", 0.15)),
        max_range_pct=float(strategy_raw.get("max_range_pct", 1.5)),
        allow_short=bool(strategy_raw.get("allow_short", True)),
        exit_on_vwap_loss=bool(strategy_raw.get("exit_on_vwap_loss", True)),
    )

    risk = RiskConfig(
        risk_per_trade_pct=float(risk_raw.get("risk_per_trade_pct", 0.5)),
        max_position_pct=float(risk_raw.get("max_position_pct", 20.0)),
        daily_loss_limit_pct=float(risk_raw.get("daily_loss_limit_pct", 2.0)),
        daily_profit_target_pct=float(risk_raw.get("daily_profit_target_pct", 3.0)),
        max_trades_per_day=int(risk_raw.get("max_trades_per_day", 4)),
        max_open_positions=int(risk_raw.get("max_open_positions", 1)),
        intraday_leverage=float(risk_raw.get("intraday_leverage", 5.0)),
    )

    session = SessionConfig(
        entry_start=_as_hhmm(session_raw.get("entry_start"), "09:30"),
        entry_cutoff=_as_hhmm(session_raw.get("entry_cutoff"), "14:30"),
        square_off=_as_hhmm(session_raw.get("square_off"), "15:12"),
        warmup_days=int(session_raw.get("warmup_days", 15)),
    )

    costs = CostConfig(
        brokerage_pct=float(costs_raw.get("brokerage_pct", 0.0003)),
        brokerage_cap=float(costs_raw.get("brokerage_cap", 20.0)),
        stt_sell_pct=float(costs_raw.get("stt_sell_pct", 0.00025)),
        exchange_txn_pct=float(costs_raw.get("exchange_txn_pct", 0.0000297)),
        sebi_pct=float(costs_raw.get("sebi_pct", 0.000001)),
        stamp_buy_pct=float(costs_raw.get("stamp_buy_pct", 0.00003)),
        gst_pct=float(costs_raw.get("gst_pct", 0.18)),
        slippage_bps=float(costs_raw.get("slippage_bps", 2.0)),
    )

    config = AppConfig(
        capital=float(raw.get("capital", 100_000)),
        mode=str(raw.get("mode", "paper")).strip().lower(),
        universe=universe,
        fyers=fyers,
        strategy=strategy,
        risk=risk,
        session=session,
        costs=costs,
        data_dir=str(raw.get("data_dir") or "data/cache"),
    )
    config.validate()
    return config
