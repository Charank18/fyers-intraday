import datetime as dt

import pandas as pd
import pytest

from trading.config import CostConfig, RiskConfig, SessionConfig, StrategyConfig, load_config
from trading.data import synthetic_candles
from trading.indicators import atr, ema, opening_range, session_vwap


@pytest.fixture(scope="session")
def demo_data():
    return synthetic_candles(symbols=("NSE:DEMO-EQ", "NSE:DEMO2-EQ"), days=25, seed=3)


def test_ema_matches_manual_recursion():
    series = pd.Series([1, 2, 3, 4, 5], dtype=float)
    result = ema(series, 3)
    alpha = 2 / (3 + 1)
    expected = series.iloc[0]
    for value in series.iloc[1:]:
        expected = alpha * value + (1 - alpha) * expected
    assert result.iloc[-1] == pytest.approx(expected)


def test_atr_positive_and_warmup_nan(demo_data):
    frame = demo_data["NSE:DEMO-EQ"]
    values = atr(frame, 14)
    assert values.iloc[:13].isna().all()
    assert (values.dropna() > 0).all()


def test_vwap_resets_each_session(demo_data):
    frame = demo_data["NSE:DEMO-EQ"]
    vwap = session_vwap(frame)
    first_of_day = vwap.groupby(vwap.index.normalize()).first()
    typical = ((frame["high"] + frame["low"] + frame["close"]) / 3).groupby(
        frame.index.normalize()
    ).first()
    pd.testing.assert_series_equal(first_of_day, typical, check_names=False, rtol=1e-9)


def test_opening_range_not_ready_inside_range(demo_data):
    frame = demo_data["NSE:DEMO-EQ"]
    high, low, ready = opening_range(frame, 3)
    first_day = frame.index.normalize()[0]
    day_ready = ready[ready.index.normalize() == first_day]
    # Range = bars 0,1,2 (09:15-09:25). Usable from the close of bar 2 onward.
    assert not day_ready.iloc[:2].any()
    assert day_ready.iloc[2:].all()
    assert (high.dropna() >= low.dropna()).all()


def test_quoted_and_unquoted_times_parse(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "capital: 50000\nmode: paper\nuniverse: ['NSE:SBIN-EQ']\n"
        "session:\n  entry_start: 09:30\n  entry_cutoff: '14:30'\n  square_off: 15:12\n",
        encoding="utf-8",
    )
    for key in ("FYERS_CLIENT_ID", "FYERS_SECRET_KEY", "FYERS_ACCESS_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    config = load_config(config_file)
    assert config.session.entry_start == dt.time(9, 30)
    assert config.session.entry_cutoff == dt.time(14, 30)
    assert config.session.square_off == dt.time(15, 12)


def test_config_rejects_bad_symbols(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "capital: 50000\nmode: paper\nuniverse: ['SBIN']\n", encoding="utf-8"
    )
    with pytest.raises(ValueError):
        load_config(config_file)


def test_risk_config_validation():
    with pytest.raises(ValueError):
        RiskConfig(risk_per_trade_pct=9).validate()
    with pytest.raises(ValueError):
        RiskConfig(daily_loss_limit_pct=0).validate()


def test_cost_defaults_are_positive():
    costs = CostConfig()
    assert costs.brokerage_cap == 20.0
    assert costs.stt_sell_pct > 0


def test_strategy_defaults_consistent():
    strategy = StrategyConfig()
    session = SessionConfig()
    assert strategy.range_bars == 3
    assert session.entry_start < session.entry_cutoff < session.square_off
