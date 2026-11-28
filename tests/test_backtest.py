import datetime as dt

import pandas as pd
import pytest

from trading.backtest import run_backtest
from trading.config import (
    AppConfig,
    CostConfig,
    FyersConfig,
    RiskConfig,
    SessionConfig,
    StrategyConfig,
)
from trading.data import synthetic_candles
from trading.strategy import ORBStrategy


def make_config(**risk_kwargs) -> AppConfig:
    return AppConfig(
        capital=100_000,
        mode="paper",
        universe=("NSE:DEMO-EQ", "NSE:DEMO2-EQ"),
        fyers=FyersConfig(client_id="TEST-100", secret_key="secret"),
        strategy=StrategyConfig(min_range_pct=0.0, max_range_pct=10.0),
        risk=RiskConfig(**risk_kwargs),
        session=SessionConfig(),
        costs=CostConfig(),
    )


@pytest.fixture(scope="module")
def data():
    return synthetic_candles(symbols=("NSE:DEMO-EQ", "NSE:DEMO2-EQ"), days=40, seed=5)


def test_prepare_adds_columns_without_mutating(data):
    frame = data["NSE:DEMO-EQ"]
    original = frame.copy()
    prepared = ORBStrategy(StrategyConfig(), SessionConfig()).prepare(frame)
    pd.testing.assert_frame_equal(frame, original)
    for column in ("ema_fast", "ema_slow", "atr", "vwap", "or_high", "or_low", "or_ready"):
        assert column in prepared.columns


def test_no_signal_during_opening_range(data):
    strategy = ORBStrategy(StrategyConfig(min_range_pct=0.0, max_range_pct=10.0), SessionConfig())
    frame = strategy.prepare(data["NSE:DEMO-EQ"])
    first_day = frame.index.normalize()[0]
    day = frame[frame.index.normalize() == first_day]
    for i in range(3):
        assert strategy.entry_signal(frame, i, "NSE:DEMO-EQ") is None


def test_backtest_runs_and_respects_intraday_constraints(data):
    config = make_config()
    result = run_backtest(config, data)

    assert result.metrics["trades"] > 0, "synthetic data should produce trades"
    assert len(result.daily_equity) > 10

    for trade in result.trades:
        assert trade.entry_time.date() == trade.exit_time.date(), "no overnight positions"
        assert trade.entry_time.time() >= dt.time(9, 30)
        assert trade.exit_time.time() <= dt.time(15, 30)
        assert trade.charges > 0
        assert trade.qty > 0
        if trade.side > 0:
            assert trade.entry_price > 0 and trade.exit_price > 0

    # every trade's net must be reflected in realized P&L
    total_net = sum(t.net for t in result.trades)
    assert result.metrics["net_pnl"] == pytest.approx(total_net, abs=1.0)


def test_backtest_never_opens_more_than_limit(data):
    config = make_config(max_open_positions=1)
    result = run_backtest(config, data)
    overlapping = 0
    for i, first in enumerate(result.trades):
        for second in result.trades[i + 1:]:
            if first.entry_time < second.exit_time and second.entry_time < first.exit_time:
                overlapping += 1
    assert overlapping == 0


def test_daily_loss_limit_caps_the_damage(data):
    config = make_config(daily_loss_limit_pct=0.5, max_trades_per_day=50,
                         risk_per_trade_pct=2.0)
    result = run_backtest(config, data)
    worst = result.metrics["worst_day_pct"]
    # Allow a little overshoot for gap fills inside the bar that hits the limit.
    assert worst > -3.5, f"daily loss limit leaked: {worst}%"


def test_metrics_are_consistent(data):
    result = run_backtest(make_config(), data)
    m = result.metrics
    assert m["starting_capital"] == 100_000
    assert m["ending_equity"] == pytest.approx(result.daily_equity.iloc[-1])
    assert m["total_return_pct"] == pytest.approx(
        (m["ending_equity"] / m["starting_capital"] - 1) * 100, abs=0.01
    )
    assert m["max_drawdown_pct"] <= 0
    assert 0 <= m["win_rate_pct"] <= 100
