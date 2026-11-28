import pytest

from trading.costs import CostModel
from trading.risk import RiskManager
from trading.config import RiskConfig


def test_brokerage_is_capped():
    costs = CostModel(brokerage_pct=0.0003, brokerage_cap=20.0)
    # 1,00,000 turnover * 0.03% = 30 -> capped at 20
    assert costs._brokerage(100_000) == pytest.approx(20.0)
    # 10,000 turnover * 0.03% = 3 -> below cap
    assert costs._brokerage(10_000) == pytest.approx(3.0)


def test_stt_only_on_sell_side():
    costs = CostModel()
    charges = costs.charges(buy_value=100_000, sell_value=0)
    assert charges.stt == 0
    charges = costs.charges(buy_value=0, sell_value=100_000)
    assert charges.stt == pytest.approx(25.0)


def test_round_trip_cost_is_material_but_small():
    costs = CostModel()
    total = costs.round_trip(entry=100.0, exit_price=101.0, qty=100)
    # turnover 20,100 -> total charges well under 1% of turnover
    assert 10 < total < 60


def test_slippage_direction():
    costs = CostModel(slippage_bps=10)  # 0.1%
    assert costs.entry_fill(100.0, side=1) == pytest.approx(100.10)
    assert costs.entry_fill(100.0, side=-1) == pytest.approx(99.90)
    assert costs.exit_fill(100.0, side=1) == pytest.approx(99.90)
    assert costs.exit_fill(100.0, side=-1) == pytest.approx(100.10)


def test_position_size_respects_risk_budget():
    risk = RiskManager(RiskConfig(risk_per_trade_pct=1.0, max_position_pct=100,
                                  intraday_leverage=5), capital=100_000)
    # risk 1% of 1L = 1000; stop 10 away -> 100 shares
    assert risk.size_position(entry=500, stop=490, equity=100_000) == 100


def test_position_size_respects_exposure_cap():
    risk = RiskManager(RiskConfig(risk_per_trade_pct=2.0, max_position_pct=10,
                                  intraday_leverage=1), capital=100_000)
    # max notional = 10,000 -> 10 shares at 1000
    assert risk.size_position(entry=1000, stop=999, equity=100_000) == 10


def test_daily_loss_limit_halts():
    risk = RiskManager(RiskConfig(daily_loss_limit_pct=2.0), capital=100_000)
    risk.start_day(__import__("datetime").date(2026, 1, 5))
    risk.record_trade(-1500)
    assert risk.can_trade()[0]
    risk.record_trade(-600)
    allowed, reason = risk.can_trade()
    assert not allowed and "loss limit" in reason


def test_daily_profit_target_halts():
    risk = RiskManager(RiskConfig(daily_profit_target_pct=3.0), capital=100_000)
    risk.start_day(__import__("datetime").date(2026, 1, 5))
    risk.record_trade(3100)
    allowed, reason = risk.can_trade()
    assert not allowed and "profit target" in reason


def test_trade_count_limit():
    risk = RiskManager(RiskConfig(max_trades_per_day=2, daily_loss_limit_pct=10,
                                  daily_profit_target_pct=100), capital=100_000)
    risk.start_day(__import__("datetime").date(2026, 1, 5))
    risk.record_trade(-10)
    risk.record_trade(-10)
    allowed, reason = risk.can_trade()
    assert not allowed and "max trades" in reason


def test_new_day_resets_state():
    import datetime as dt

    risk = RiskManager(RiskConfig(max_trades_per_day=1), capital=100_000)
    risk.start_day(dt.date(2026, 1, 5))
    risk.record_trade(-50)
    assert not risk.can_trade()[0]
    risk.start_day(dt.date(2026, 1, 6))
    assert risk.can_trade()[0]
